import csv
from datetime import date
import hashlib
from html import unescape
import io
import json
import os
from pathlib import Path
import re
from urllib.parse import quote_plus, urljoin, urlparse
from urllib.request import Request, urlopen

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from core.course_discovery import (
    DEFAULT_USER_AGENT,
    FetchResult,
    _build_robot_parser,
    _classify_link_priority,
    _is_blocked_or_captcha,
    _normalize_url,
    default_http_fetcher,
    fetch_with_retry,
    run_university_discovery_sync,
    validate_public_https_url,
)
from core.models import Country, Course, DiscoveryJob, OfficialSource, University, UniversityAlias
from core.source_adapters import (
    extract_university_metadata_from_html,
    reconcile_country_university_coverage,
)

ACRONYM_KEEP = {'KAIST', 'POSTECH', 'UNIST', 'GIST', 'DGIST', 'KOREATECH', 'KMOU', 'PNU', 'CNU', 'SNU', 'KU'}
COUNTRY_ISO_MAP = {
    'Australia': 'AU',
    'United Kingdom': 'GB',
    'Canada': 'CA',
    'New Zealand': 'NZ',
    'Malaysia': 'MY',
    'South Korea': 'KR',
}


def canonical_domain(url):
    host = (urlparse((url or '').strip()).hostname or '').lower().removeprefix('www.')
    return host[:255]


def _clean_html_text(raw):
    text = re.sub(r'<[^>]+>', ' ', raw or '')
    return re.sub(r'\s+', ' ', unescape(text)).strip()


def _split_name_and_aliases(raw_name):
    """Extract canonical name and aliases (acronyms, former names) without losing identity."""
    text = re.sub(r'\s+', ' ', unescape(raw_name or '')).strip()
    aliases = []

    prev_match = re.search(r'\(Previously known as\s*:\s*([^)]+)\)', text, re.I)
    if prev_match:
        aliases.append(prev_match.group(1).strip())
        text = re.sub(r'\(Previously known as\s*:\s*[^)]+\)', '', text, flags=re.I).strip()

    if text.endswith('(The)'):
        text = 'The ' + text[:-5].strip()

    for paren in re.findall(r'\(([^)]{2,30})\)', text):
        aliases.append(paren.strip())
    clean_name = re.sub(r'\s*\([^)]*\)\s*', ' ', text).strip(' ,-')
    return clean_name or text, [a for a in aliases if a]


def _title_case_korean_name(raw):
    words = raw.split()
    out = []
    small = {'of', 'and', 'for', 'the', 'in', 'at', 'on'}
    for idx, word in enumerate(words):
        upper = word.upper()
        if upper in ACRONYM_KEEP:
            out.append(upper)
        elif idx > 0 and word.lower() in small:
            out.append(word.lower())
        else:
            out.append(word.capitalize())
    return ' '.join(out)


def classify_institution_profile(raw_name, country_name='', source_hint='', raw_type=''):
    """
    Distinguish recognized universities, university colleges, foreign branch campuses,
    vocational/non-degree providers, and closed/merged institutions without misclassifying every provider.
    Returns (is_university_scope: bool, institution_type: str, institution_status: str).
    """
    low = f'{raw_name} {raw_type} {source_hint}'.lower()
    name_low = (raw_name or '').strip().lower()

    if any(tok in low for tok in ('closed', 'defunct', 'ceased operating', 'abolished')):
        return False, University.INSTITUTION_TYPE_NON_DEGREE, University.INSTITUTION_STATUS_CLOSED
    if any(tok in low for tok in ('merged into', 'amalgamated into')):
        return False, University.INSTITUTION_TYPE_RECOGNIZED_HEI, University.INSTITUTION_STATUS_MERGED

    if any(tok in name_low for tok in ('tafe ', 'tafensw', 'polytechnic institute', 'vocational', 'skill centre', 'training centre', 'english language centre', 'esl ')):
        return False, University.INSTITUTION_TYPE_VOCATIONAL, University.INSTITUTION_STATUS_ACTIVE
    if any(tok in name_low for tok in ('university college', 'kolej universiti')):
        return True, University.INSTITUTION_TYPE_UNIVERSITY_COLLEGE, University.INSTITUTION_STATUS_ACTIVE

    branch_markers = (
        'malaysia campus', 'sarawak', 'branch campus',
        'monash university malaysia', 'curtin university malaysia', 'swinburne university',
        'nottingham malaysia', 'heriot-watt university malaysia', 'reading malaysia',
        'southampton malaysia', 'xiamen university malaysia', 'newcastle university medicine malaysia',
    )
    if any(bm in name_low for bm in branch_markers) or 'branch' in (raw_type or '').lower():
        return True, University.INSTITUTION_TYPE_BRANCH, University.INSTITUTION_STATUS_ACTIVE

    if 'college' in name_low and not any(
        k in name_low for k in ('university', 'universiti', 'universite', 'université', 'kaist', 'postech', 'unist', 'gist', 'dgist', 'imperial college', "king's college")
    ):
        return False, University.INSTITUTION_TYPE_INDEPENDENT_COLLEGE, University.INSTITUTION_STATUS_ACTIVE

    if 'national ' in name_low and ('university' in name_low or country_name == 'South Korea'):
        return True, University.INSTITUTION_TYPE_NATIONAL, University.INSTITUTION_STATUS_ACTIVE
    if country_name == 'Malaysia' and ('eakrbyipts' in (source_hint or '').lower() or 'private' in (raw_type or '').lower()):
        return True, University.INSTITUTION_TYPE_PRIVATE, University.INSTITUTION_STATUS_ACTIVE
    if 'private' in (raw_type or '').lower():
        return True, University.INSTITUTION_TYPE_PRIVATE, University.INSTITUTION_STATUS_ACTIVE
    if any(k in name_low for k in ('university', 'universiti', 'universite', 'université', 'kaist', 'postech', 'unist', 'gist', 'dgist')):
        return True, University.INSTITUTION_TYPE_PUBLIC, University.INSTITUTION_STATUS_ACTIVE
    return True, University.INSTITUTION_TYPE_RECOGNIZED_HEI, University.INSTITUTION_STATUS_ACTIVE


class OfficialDomainVerificationService:
    """Verifies official institution domains and extracts safe official metadata/logos."""

    @staticmethod
    def verify_university_website(university, fetcher=None):
        """
        Verify official_website via robots.txt + SSRF-safe HTTPS fetch,
        extract admission_website, course_catalogue_url, and validate logo URL MIME type.
        """
        if fetcher is None:
            fetcher = default_http_fetcher

        if not university.official_website:
            return {'verified': False, 'reason': 'No official website URL stored.'}

        try:
            safe_url = validate_public_https_url(university.official_website, resolve_dns=False)
        except ValidationError as exc:
            return {'verified': False, 'reason': exc.messages[0]}

        rp = _build_robot_parser(safe_url, fetcher)
        if rp and not rp.can_fetch(DEFAULT_USER_AGENT, safe_url):
            return {'verified': False, 'reason': 'Disallowed by robots.txt'}

        res = fetch_with_retry(fetcher, safe_url, max_retries=1)
        blocked = _is_blocked_or_captcha(res)
        if blocked:
            return {'verified': False, 'reason': f'Blocked: {blocked}'}
        if res.status != 200 or not res.body:
            return {'verified': False, 'reason': f'HTTP {res.status}: {res.error}'}

        final_url = _normalize_url(res.url or safe_url)
        meta = extract_university_metadata_from_html(res.body, final_url)
        if not meta.get('logo_url'):
            for img_pat in (
                r'<header[^>]*>.*?<img[^>]+(?:src|data-src)=["\']([^"\']+)["\']',
                r'<meta[^>]+property=["\']og:logo["\'][^>]+content=["\']([^"\']+)["\']',
                r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
                r'<link[^>]+rel=["\'](?:apple-touch-icon|shortcut\s+icon|icon)["\'][^>]+href=["\']([^"\']+)["\']',
            ):
                og_match = re.search(img_pat, res.body, re.I | re.S)
                if not og_match:
                    continue
                cand_src = og_match.group(1).strip()
                if not cand_src or cand_src.lower().startswith('data:'):
                    continue
                candidate_logo = _normalize_url(urljoin(final_url, cand_src))
                if candidate_logo and OfficialDomainVerificationService.validate_image_url(candidate_logo):
                    meta['logo_url'] = candidate_logo
                    break

        changed = []
        if final_url:
            dom = canonical_domain(final_url)
            if dom and university.official_domain != dom:
                if university.official_domain:
                    # Preserve prior official domain host as alias before updating canonical domain
                    old_key = University.build_canonical_key(university.official_domain)
                    if old_key and old_key != university.canonical_key:
                        UniversityAlias.objects.get_or_create(
                            university=university,
                            normalized_alias=old_key,
                            defaults={'alias_name': university.official_domain[:255]},
                        )
                p_final = urlparse(final_url)
                university.official_website = f'{p_final.scheme}://{p_final.netloc}'
                university.official_domain = dom
                changed.extend(['official_website', 'official_domain'])

        nav_fields = (
            'admission_website',
            'international_page_url',
            'undergrad_catalogue_url',
            'postgrad_catalogue_url',
            'tuition_page_url',
            'scholarship_page_url',
            'english_page_url',
            'bangladesh_requirements_url',
            'academic_calendar_url',
            'application_portal_url',
        )
        for nf in nav_fields:
            if meta.get(nf) and not getattr(university, nf):
                setattr(university, nf, meta[nf][:500])
                changed.append(nf)
        if meta.get('established_year') and not university.established_year:
            university.established_year = meta['established_year']
            changed.append('established_year')
        if meta.get('admission_contact_email') and not university.admission_contact_email:
            university.admission_contact_email = meta['admission_contact_email'][:254]
            changed.append('admission_contact_email')
        if meta.get('local_name') and not university.local_name:
            university.local_name = meta['local_name'][:255]
            changed.append('local_name')

        if not university.course_catalogue_url:
            cat_choice = meta.get('postgrad_catalogue_url') or meta.get('undergrad_catalogue_url')
            if not cat_choice:
                for m_href, m_txt in re.findall(
                    r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', res.body, re.I | re.S
                ):
                    abs_l = _normalize_url(urljoin(final_url, m_href))
                    if abs_l and _classify_link_priority(abs_l, {'text': _clean_html_text(m_txt)}) == 'catalogue':
                        cat_choice = abs_l
                        break
            if cat_choice and canonical_domain(cat_choice).endswith(canonical_domain(final_url)):
                university.course_catalogue_url = cat_choice[:200]
                changed.append('course_catalogue_url')

        target_logo_url = meta.get('logo_url') or university.logo_url
        if target_logo_url:
            if not university.logo_url:
                university.logo_url = target_logo_url
                university.logo_source_url = target_logo_url
                university.logo_verified_at = timezone.now()
                changed.extend(['logo_url', 'logo_source_url', 'logo_verified_at'])
            local_ok = bool(
                university.logo_storage_path
                and (Path(settings.BASE_DIR) / 'static' / university.logo_storage_path).is_file()
            )
            if not local_ok:
                cached_path = OfficialDomainVerificationService.cache_logo_locally(
                    university, target_logo_url
                )
                if cached_path:
                    university.logo_storage_path = cached_path
                    university.logo_status = University.LOGO_VERIFIED_LOCAL
                    university.logo_error = ''
                    university.logo_verified_at = timezone.now()
                    changed.extend(['logo_storage_path', 'logo_status', 'logo_error', 'logo_verified_at'])
                elif university.logo_status != University.LOGO_REMOTE_ONLY:
                    university.logo_status = University.LOGO_REMOTE_ONLY
                    changed.append('logo_status')
        elif not university.logo_url and not university.logo_storage_path and university.logo_status != University.LOGO_MISSING:
            university.logo_status = University.LOGO_MISSING
            changed.append('logo_status')

        now_ts = timezone.now()
        today = date.today()
        university.last_verified_date = today
        university.recognition_status = University.RECOGNITION_RECOGNIZED
        if university.verification_status in (
            University.VERIF_DISCOVERED,
            University.VERIF_RETRY_PENDING,
        ):
            university.verification_status = University.VERIF_DOMAIN_VERIFIED
            changed.append('verification_status')
        university.source_status = 'HTTP_200_VERIFIED'
        university.is_demo = False
        changed.extend(['last_verified_date', 'recognition_status', 'source_status', 'is_demo'])
        university.save(update_fields=list(dict.fromkeys(changed)))

        OfficialSource.objects.update_or_create(
            university=university,
            source_url=final_url[:500],
            defaults={
                'source_type': 'homepage',
                'canonical_url': final_url[:500],
                'content_hash': hashlib.sha256((res.body or '').encode('utf-8', 'ignore')).hexdigest(),
                'http_status': res.status,
                'last_checked_at': now_ts,
                'last_successful_fetch_at': now_ts,
                'verification_status': 'VERIFIED',
                'error_message': '',
            },
        )
        return {'verified': True, 'updated_fields': changed}

    @staticmethod
    def is_valid_image_bytes(raw, content_type=''):
        """Validate image magic bytes and reject HTML/script payloads."""
        if not raw or len(raw) < 64 or len(raw) > 512 * 1024:
            return False, 'Invalid file size'
        head = raw[:512].lstrip()
        if head[:4] == b'\x89PNG':
            return True, '.png'
        if head[:3] == b'\xff\xd8\xff':
            return True, '.jpg'
        if head[:6] in (b'GIF87a', b'GIF89a'):
            return True, '.gif'
        if head[:4] == b'RIFF' and raw[8:12] == b'WEBP':
            return True, '.webp'
        if head[:4] == b'\x00\x00\x01\x00':
            return True, '.ico'
        head_txt = head.decode('utf-8', 'ignore').lower()
        if '<svg' in head_txt:
            full_low = raw.decode('utf-8', 'ignore').lower()
            if '<script' in full_low:
                return False, 'Unsafe SVG script tag rejected'
            return True, '.svg'
        return False, f'Unrecognized image payload ({content_type or "unknown"})'

    @staticmethod
    def cache_logo_locally(university, logo_url):
        """Cache verified SVG/PNG/JPEG/WebP official logo locally after magic-byte validation."""
        try:
            safe_img = validate_public_https_url(logo_url, resolve_dns=False)
            req = Request(safe_img, headers={'User-Agent': DEFAULT_USER_AGENT})
            with urlopen(req, timeout=8) as resp:
                ct = (resp.headers.get('Content-Type') or '').lower()
                if resp.status != 200 or (ct and not ct.startswith('image/') and 'svg' not in ct):
                    university.logo_error = f'Invalid HTTP/Content-Type ({resp.status}, {ct[:40]})'[:255]
                    return ''
                raw = resp.read(512 * 1024 + 1)
                ok, info = OfficialDomainVerificationService.is_valid_image_bytes(raw, ct)
                if not ok:
                    university.logo_error = info[:255]
                    return ''
                logos_dir = Path(settings.BASE_DIR) / 'static' / 'core' / 'logos'
                logos_dir.mkdir(parents=True, exist_ok=True)
                filename = f'{university.slug or university.pk}{info}'
                target = logos_dir / filename
                target.write_bytes(raw)
                university.logo_error = ''
                return f'core/logos/{filename}'
        except Exception as exc:
            university.logo_error = str(exc)[:255]
            return ''

    @staticmethod
    def reconcile_logo_statuses():
        """Audit existing universities and mark verified_local / remote_only / missing cleanly."""
        static_root = Path(settings.BASE_DIR) / 'static'
        counts = {'verified_local': 0, 'remote_only': 0, 'missing': 0, 'failed': 0}
        to_update = []
        for u in University.objects.filter(is_active=True).only(
            'id', 'logo_storage_path', 'logo_url', 'logo_status', 'logo_error'
        ):
            target_status = University.LOGO_MISSING
            if u.logo_storage_path and (static_root / u.logo_storage_path).is_file():
                target_status = University.LOGO_VERIFIED_LOCAL
            elif u.logo_url:
                target_status = University.LOGO_REMOTE_ONLY
            elif u.logo_error:
                target_status = University.LOGO_FAILED
            counts[target_status] += 1
            if u.logo_status != target_status:
                u.logo_status = target_status
                to_update.append(u)
        if to_update:
            University.objects.bulk_update(to_update, ['logo_status'], batch_size=250)
        return counts

    @staticmethod
    def validate_image_url(image_url):
        """Check that an official logo URL resolves with an image/* Content-Type."""
        try:
            safe_img = validate_public_https_url(image_url, resolve_dns=False)
        except ValidationError:
            return False
        try:
            req = Request(safe_img, method='HEAD', headers={'User-Agent': DEFAULT_USER_AGENT})
            with urlopen(req, timeout=6) as resp:
                ct = (resp.headers.get('Content-Type') or '').lower()
                return resp.status == 200 and ct.startswith('image/')
        except Exception:
            return False


class UniversityDiscoveryService:
    """
    Discovers officially recognized universities across the six target countries
    from authoritative government/national directories and resolves duplicates cleanly.
    """

    COUNTRY_SOURCE_SPECS = {
        'Australia': {
            'source_name': 'Australian Government — Study Australia Official University List',
            'source_url': 'https://www.studyaustralia.gov.au/en/plan-your-studies/list-of-australian-universities',
            'adapter': 'au_studyaustralia',
        },
        'United Kingdom': {
            'source_name': 'UK Home Office — Register of Licensed Student Sponsors (HEI)',
            'source_url': 'https://www.gov.uk/api/content/government/publications/register-of-licensed-sponsors-students',
            'adapter': 'uk_gov_sponsors',
        },
        'New Zealand': {
            'source_name': 'Universities New Zealand — Te Pōkai Tara (Statutory Universities)',
            'source_url': 'https://www.universitiesnz.ac.nz/universities',
            'adapter': 'nz_universities',
        },
        'Canada': {
            'source_name': 'Canadian Information Centre for International Credentials (CICIC) — Recognized Canadian Universities',
            'source_url': 'https://www.cicic.ca/869/canadian_universities.canada',
            'adapter': 'ca_cicic',
        },
        'Malaysia': {
            'source_name': 'Malaysian Qualifications Agency (MQA) — Malaysian Qualifications Register',
            'source_url': 'https://www2.mqa.gov.my/mqr/english/eakrbyipta.cfm',
            'secondary_url': 'https://www2.mqa.gov.my/mqr/english/eakrbyipts.cfm',
            'adapter': 'my_mqa',
        },
        'South Korea': {
            'source_name': 'Study in Korea (NIIED / Korean Ministry of Education) — IEQAS Certified Universities',
            'source_url': 'https://www.studyinkorea.go.kr/en/plan/certifiedUniversity.do',
            'adapter': 'kr_studyinkorea',
        },
    }

    def __init__(self, fetcher=None):
        self.fetcher = fetcher or default_http_fetcher

    def _safe_get(self, url):
        try:
            safe_url = validate_public_https_url(url, resolve_dns=False)
        except ValidationError as exc:
            return FetchResult(url=url, status=0, error=f'SSRF blocked: {exc.messages[0]}')

        rp = _build_robot_parser(safe_url, self.fetcher)
        if rp and not rp.can_fetch(DEFAULT_USER_AGENT, safe_url):
            return FetchResult(url=safe_url, status=403, error='Disallowed by robots.txt')

        return fetch_with_retry(self.fetcher, safe_url, max_retries=2)

    @staticmethod
    def _resolve_existing_university(country, name, domain, aliases):
        """Match canonical identity across official domain, canonical name key, and aliases."""
        qs = University.objects.filter(country=country)
        if domain:
            by_domain = qs.filter(official_domain__iexact=domain).first()
            if by_domain:
                return by_domain

        raw_variants = [name, *aliases]
        if ' - ' in name:
            raw_variants.append(name.split(' - ', 1)[0].strip())
        if ',' in name:
            raw_variants.append(name.split(',')[-1].strip())
        cand_keys = [University.build_canonical_key(v) for v in raw_variants]
        cand_keys = [k for k in cand_keys if k]

        for key in cand_keys:
            by_key = qs.filter(canonical_key=key).first()
            if by_key:
                return by_key
            by_alias = qs.filter(aliases__normalized_alias=key).first()
            if by_alias:
                return by_alias

        for uni in qs.only('id', 'name', 'canonical_key'):
            uni_key = uni.canonical_key or University.build_canonical_key(uni.name)
            if uni_key in cand_keys:
                return uni

        return qs.filter(name__iexact=name).first()

    @staticmethod
    def _deduplicate_country_records(country):
        """Merge legacy seeded demo duplicates cleanly onto verified canonical universities."""
        demos = list(University.objects.filter(country=country, is_demo=True).order_by('id'))
        non_demos = list(University.objects.filter(country=country, is_demo=False).order_by('id'))
        if demos and non_demos:
            for nd in non_demos:
                nd_keys = {nd.canonical_key or University.build_canonical_key(nd.name)}
                if ' - ' in nd.name:
                    nd_keys.add(University.build_canonical_key(nd.name.split(' - ', 1)[0]))
                if ',' in nd.name:
                    nd_keys.add(University.build_canonical_key(nd.name.split(',')[-1]))
                for alias in nd.aliases.all():
                    nd_keys.add(alias.normalized_alias)
                for demo in demos:
                    if not demo.pk:
                        continue
                    d_key = University.build_canonical_key(demo.name)
                    if d_key in nd_keys:
                        for course in demo.courses.all():
                            conflict = nd.courses.filter(
                                degree_level=course.degree_level,
                                name__iexact=course.name,
                            ).exists()
                            if not conflict:
                                course.university = nd
                                course.save(update_fields=['university'])
                        demo.scholarships.update(university=nd)
                        demo.campuses.update(university=nd)
                        norm_alias = University.build_canonical_key(demo.name)
                        if norm_alias and norm_alias != nd.canonical_key:
                            UniversityAlias.objects.get_or_create(
                                university=nd,
                                normalized_alias=norm_alias,
                                defaults={'alias_name': demo.name[:255]},
                            )
                        demo.delete()

        # Merge same-country duplicate institutions sharing identical official_domain
        from django.db.models import F
        seen_by_dom = {}
        for u in University.objects.filter(country=country, is_active=True).exclude(official_domain='').order_by('is_demo', F('qs_ranking').asc(nulls_last=True), 'id'):
            dom = (u.official_domain or '').lower().removeprefix('www.')
            if not dom:
                continue
            canonical = seen_by_dom.get(dom)
            if canonical is None:
                seen_by_dom[dom] = u
                continue
            for course in u.courses.all():
                if not canonical.courses.filter(degree_level=course.degree_level, name__iexact=course.name).exists():
                    course.university = canonical
                    course.save(update_fields=['university'])
            u.scholarships.update(university=canonical)
            u.campuses.update(university=canonical)
            for rk in u.rankings.all():
                if not canonical.rankings.filter(ranking_edition=rk.ranking_edition, ranking_provider=rk.ranking_provider).exists():
                    rk.university = canonical
                    rk.save(update_fields=['university'])
            for field_name in ('official_website', 'course_catalogue_url', 'undergrad_catalogue_url', 'postgrad_catalogue_url', 'logo_url', 'admission_website'):
                if not getattr(canonical, field_name) and getattr(u, field_name):
                    setattr(canonical, field_name, getattr(u, field_name))
            if canonical.qs_ranking is None and u.qs_ranking is not None:
                canonical.qs_ranking = u.qs_ranking
                canonical.qs_rank_display = u.qs_rank_display
                canonical.qs_ranking_year = u.qs_ranking_year
                canonical.ranking_status = u.ranking_status
            canonical.save()
            norm_alias = University.build_canonical_key(u.name)
            if norm_alias and norm_alias != canonical.canonical_key:
                UniversityAlias.objects.get_or_create(
                    university=canonical,
                    normalized_alias=norm_alias,
                    defaults={'alias_name': u.name[:255]},
                )
            u.delete()

    def _upsert_discovered_records(self, country, source_name, source_url, records):
        created = 0
        updated = 0
        duplicates = 0
        today = date.today()

        with transaction.atomic():
            for existing_uni in University.objects.filter(country=country, canonical_key=''):
                existing_uni.canonical_key = University.build_canonical_key(existing_uni.name)
                existing_uni.save(update_fields=['canonical_key'])
            for rec in records:
                raw_name = (rec.get('name') or '').strip()
                if not raw_name:
                    continue
                name, extracted_aliases = _split_name_and_aliases(raw_name)
                in_scope, inst_type, inst_status = classify_institution_profile(
                    name,
                    country_name=country.name,
                    source_hint=rec.get('recognition_source_url') or source_url,
                    raw_type=rec.get('institution_type') or '',
                )
                if not in_scope and inst_status == University.INSTITUTION_STATUS_ACTIVE:
                    continue
                all_aliases = list(dict.fromkeys([*(rec.get('aliases') or []), *extracted_aliases]))
                website = (rec.get('official_website') or '').strip()
                admission_url = (rec.get('admission_website') or '').strip()
                if website:
                    try:
                        website = validate_public_https_url(website, resolve_dns=False)
                    except ValidationError:
                        website = ''
                domain = canonical_domain(website)
                is_active_inst = inst_status == University.INSTITUTION_STATUS_ACTIVE

                existing = self._resolve_existing_university(country, name, domain, all_aliases)
                if existing is None:
                    uni = University.objects.create(
                        country=country,
                        name=name[:255],
                        local_name=(rec.get('local_name') or '')[:255],
                        official_legal_name=(rec.get('official_legal_name') or name)[:255],
                        official_identifier=(rec.get('official_identifier') or '')[:120],
                        institution_type=inst_type,
                        institution_status=inst_status,
                        campus_location=(rec.get('campus_location') or rec.get('city') or '')[:255],
                        city=(rec.get('city') or '')[:120],
                        state_province=(rec.get('state_province') or '')[:120],
                        official_website=website,
                        official_domain=domain,
                        admission_website=admission_url[:500],
                        recognition_source_name=source_name[:255],
                        recognition_source_url=(rec.get('recognition_source_url') or source_url)[:500],
                        recognition_status=(
                            University.RECOGNITION_RECOGNIZED
                            if website
                            else University.RECOGNITION_PENDING
                        ),
                        last_verified_date=today,
                        is_demo=False,
                        is_active=is_active_inst,
                    )
                    for alias in all_aliases:
                        norm = University.build_canonical_key(alias)
                        if norm and norm != uni.canonical_key:
                            UniversityAlias.objects.get_or_create(
                                university=uni,
                                normalized_alias=norm,
                                defaults={'alias_name': alias[:255]},
                            )
                    created += 1
                    continue

                changed_fields = []
                if existing.is_demo:
                    existing.is_demo = False
                    changed_fields.append('is_demo')
                if not existing.institution_type or existing.institution_type == University.INSTITUTION_TYPE_RECOGNIZED_HEI:
                    if existing.institution_type != inst_type:
                        existing.institution_type = inst_type
                        changed_fields.append('institution_type')
                if inst_status in (University.INSTITUTION_STATUS_CLOSED, University.INSTITUTION_STATUS_MERGED):
                    existing.institution_status = inst_status
                    existing.is_active = False
                    changed_fields.extend(['institution_status', 'is_active'])
                if rec.get('local_name') and not existing.local_name:
                    existing.local_name = rec['local_name'][:255]
                    changed_fields.append('local_name')
                if rec.get('official_identifier') and not existing.official_identifier:
                    existing.official_identifier = rec['official_identifier'][:120]
                    changed_fields.append('official_identifier')
                if website and not existing.official_website:
                    existing.official_website = website
                    existing.official_domain = domain
                    changed_fields.extend(['official_website', 'official_domain'])
                if admission_url and not existing.admission_website:
                    existing.admission_website = admission_url[:500]
                    changed_fields.append('admission_website')
                if rec.get('city') and not existing.city:
                    existing.city = rec['city'][:120]
                    changed_fields.append('city')
                if (rec.get('campus_location') or rec.get('city')) and not existing.campus_location:
                    existing.campus_location = (rec.get('campus_location') or rec.get('city'))[:255]
                    changed_fields.append('campus_location')
                if not existing.recognition_source_name:
                    existing.recognition_source_name = source_name[:255]
                    existing.recognition_source_url = (rec.get('recognition_source_url') or source_url)[:500]
                    changed_fields.extend(['recognition_source_name', 'recognition_source_url'])

                if changed_fields:
                    existing.last_verified_date = today
                    existing.recognition_status = (
                        University.RECOGNITION_RECOGNIZED
                        if existing.official_website
                        else University.RECOGNITION_PENDING
                    )
                    changed_fields.extend(['last_verified_date', 'recognition_status'])
                    existing.save(update_fields=list(dict.fromkeys(changed_fields)))
                    updated += 1
                else:
                    duplicates += 1

                for alias in all_aliases:
                    norm = University.build_canonical_key(alias)
                    if norm and norm != existing.canonical_key:
                        UniversityAlias.objects.get_or_create(
                            university=existing,
                            normalized_alias=norm,
                            defaults={'alias_name': alias[:255]},
                        )

        return created, updated, duplicates

    def _parse_australia(self, res):
        links = re.findall(
            r'<a[^>]+href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>',
            res.body,
            re.I | re.S,
        )
        records = []
        seen_domains = set()
        for href, raw_label in links:
            label = _clean_html_text(raw_label)
            name = re.sub(r"['’]s website$", '', label, flags=re.I).strip()
            lower_href = href.lower()
            if '.edu.au' not in lower_href and "'s website" not in label.lower() and "’s website" not in label.lower():
                continue
            if not name or 'university' not in name.lower():
                continue
            p = urlparse(href)
            root_host = (p.hostname or '').lower()
            base_host = root_host[6:] if root_host.startswith('study.') else root_host
            official_site = f'https://{base_host}' if base_host else href
            dom = canonical_domain(official_site)
            if not dom or 'studyaustralia.gov.au' in dom or dom in seen_domains:
                continue
            seen_domains.add(dom)
            records.append({
                'name': name,
                'official_website': official_site,
                'admission_website': href,
            })
        return records, len(records)

    def _parse_uk(self, res):
        data = json.loads(res.body)
        attachments = data.get('details', {}).get('attachments', [])
        csv_url = ''
        for att in attachments:
            if (att.get('url') or '').lower().endswith('.csv'):
                csv_url = att['url']
                break
        if not csv_url:
            return [], None

        csv_res = self._safe_get(csv_url)
        if csv_res.status != 200 or not csv_res.body:
            raise RuntimeError(f'Failed to download UK sponsor CSV: {csv_res.status} {csv_res.error}')

        reader = csv.DictReader(io.StringIO(csv_res.body))
        records = []
        seen_names = set()
        for row in reader:
            sponsor_type = (row.get('Sponsor Type') or '').lower()
            route = (row.get('Route') or '').lower()
            status = (row.get('Status') or '').lower()
            name = (row.get('Sponsor Name') or '').strip()
            if 'higher education institution' not in sponsor_type or 'student' not in route:
                continue
            # Exclude commercial Ltd colleges unless holding explicit University title or Track Record
            lower_name = name.lower()
            if ('limited' in lower_name or lower_name.endswith(' ltd')) and 'university' not in lower_name:
                continue
            if 'university' not in lower_name and 'track record' not in status:
                continue
            key = University.build_canonical_key(name)
            if not key or key in seen_names:
                continue
            seen_names.add(key)
            city = (row.get('Town/City') or '').strip()
            records.append({
                'name': name,
                'city': city,
                'campus_location': city,
                'recognition_source_url': csv_url,
            })
        return records, len(records)

    def _parse_new_zealand(self, res):
        links = re.findall(
            r'<a[^>]+href=["\'](https?://[^"\']*\.ac\.nz[^"\']*)["\'][^>]*>(.*?)</a>',
            res.body,
            re.I | re.S,
        )
        records = []
        seen_domains = set()
        for href, raw_label in links:
            dom = canonical_domain(href)
            if not dom or 'universitiesnz' in dom or dom in seen_domains:
                continue
            label = _clean_html_text(raw_label)
            if 'university' not in label.lower() and 'aut' not in dom:
                continue
            name = label if label and 'website' not in label.lower() else dom
            seen_domains.add(dom)
            p = urlparse(href)
            records.append({
                'name': name,
                'official_website': f'https://{p.hostname}',
            })
        return records, 8

    def _parse_canada(self, res):
        cicic_items = re.findall(
            r'"city":"([^"]*)","name":"<a href=\\?\'(/849/search\.canada\?id=\d+)\\?\'>([^"<]+)"',
            res.body,
        )
        if cicic_items:
            records = []
            seen_keys = set()
            for city, rel_url, raw_name in cicic_items:
                clean_name = re.sub(r'\s+', ' ', unescape(raw_name)).strip()
                lower = clean_name.lower()
                if 'university' not in lower and 'université' not in lower and 'universite' not in lower:
                    continue
                if 'college' in lower and 'university college' not in lower:
                    continue
                base_name = re.sub(r'\s*\([^)]*\)\s*', ' ', clean_name).strip()
                key = University.build_canonical_key(base_name)
                if not key or key in seen_keys:
                    continue
                seen_keys.add(key)
                clean_city = re.sub(r'\s+', ' ', unescape(city)).strip()
                records.append({
                    'name': base_name,
                    'city': clean_city,
                    'campus_location': clean_city,
                    'recognition_source_url': urljoin('https://www.cicic.ca', rel_url),
                })
            return records, len(records)

        links = re.findall(
            r'<a[^>]+href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>',
            res.body,
            re.I | re.S,
        )
        skip_hosts = ('univcan', 'cicic', 'universityaffairs', 'twitter', 'x.com', 'facebook', 'linkedin', 'youtube', 'instagram')
        records = []
        seen_domains = set()
        for href, raw_label in links:
            dom = canonical_domain(href)
            if not dom or any(sh in dom for sh in skip_hosts) or dom in seen_domains:
                continue
            name = _clean_html_text(raw_label)
            if not name or len(name) < 4:
                continue
            seen_domains.add(dom)
            records.append({
                'name': name,
                'official_website': f'https://{(urlparse(href).hostname or "").lower()}',
            })
        return records, len(records)

    def _parse_malaysia(self, pub_res, priv_res=None):
        records = []
        seen_keys = set()
        for res, src_url in [(pub_res, pub_res.url), (priv_res, priv_res.url if priv_res else '')]:
            if not res or res.status != 200 or not res.body:
                continue
            links = re.findall(
                r'<a[^>]+href=["\']([^"\']*(?:eiptaKPList|eakrKPList)[^"\']*)["\'][^>]*>(.*?)</a>',
                res.body,
                re.I | re.S,
            )
            for href, raw_label in links:
                label = _clean_html_text(raw_label)
                if not label or len(label) < 4:
                    continue
                name, aliases = _split_name_and_aliases(label)
                key = University.build_canonical_key(name)
                if not key or key in seen_keys:
                    continue
                seen_keys.add(key)
                records.append({
                    'name': name,
                    'aliases': aliases,
                    'recognition_source_url': urljoin(src_url, href),
                })
        return records, len(records)

    def _parse_south_korea(self, res):
        match = re.search(
            r'<dt>\s*Universities\s*\((\d+)\)\s*</dt>\s*<dd>\s*<p[^>]*>(.*?)</p>',
            res.body,
            re.I | re.S,
        )
        if not match:
            return [], None
        auth_total = int(match.group(1))
        raw_list = _clean_html_text(match.group(2))
        records = []
        seen_keys = set()
        for token in raw_list.split(','):
            item = token.strip()
            if not item:
                continue
            raw_clean, aliases = _split_name_and_aliases(item)
            title_name = _title_case_korean_name(raw_clean)
            key = University.build_canonical_key(title_name)
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            records.append({
                'name': title_name,
                'aliases': aliases,
            })
        return records, auth_total

    def discover_country(self, country):
        """Run official university discovery and coverage reconciliation for one Country."""
        spec = self.COUNTRY_SOURCE_SPECS.get(country.name)
        if not spec:
            return DiscoveryJob.objects.create(
                country=country,
                source_name='Unconfigured Country Directory',
                status=DiscoveryJob.STATUS_FAILED,
                report_notes=f'No authoritative discovery adapter configured for {country.name}.',
                finished_at=timezone.now(),
            )

        job = DiscoveryJob.objects.create(
            country=country,
            source_name=spec['source_name'],
            source_url=spec['source_url'],
            status=DiscoveryJob.STATUS_RUNNING,
        )

        res = self._safe_get(spec['source_url'])
        blocked = _is_blocked_or_captcha(res)
        if blocked or res.status != 200 or not res.body:
            job.status = DiscoveryJob.STATUS_RESTRICTED if blocked else DiscoveryJob.STATUS_FAILED
            job.failed_count = 1
            job.report_notes = blocked or res.error or f'HTTP {res.status}'
            job.finished_at = timezone.now()
            job.save()
            reconcile_country_university_coverage(
                country,
                authoritative_source_name=spec['source_name'],
                authoritative_source_url=spec['source_url'],
            )
            return job

        try:
            adapter = spec['adapter']
            if adapter == 'au_studyaustralia':
                records, auth_total = self._parse_australia(res)
            elif adapter == 'uk_gov_sponsors':
                records, auth_total = self._parse_uk(res)
            elif adapter == 'nz_universities':
                records, auth_total = self._parse_new_zealand(res)
            elif adapter in ('ca_cicic', 'ca_univcan'):
                records, auth_total = self._parse_canada(res)
            elif adapter == 'my_mqa':
                priv_res = self._safe_get(spec['secondary_url']) if spec.get('secondary_url') else None
                records, auth_total = self._parse_malaysia(res, priv_res)
            elif adapter == 'kr_studyinkorea':
                records, auth_total = self._parse_south_korea(res)
            else:
                records, auth_total = [], None
        except Exception as exc:
            job.status = DiscoveryJob.STATUS_FAILED
            job.failed_count = 1
            job.report_notes = f'Parse error: {exc}'
            job.finished_at = timezone.now()
            job.save()
            return job

        created, updated, duplicates = self._upsert_discovered_records(
            country=country,
            source_name=spec['source_name'],
            source_url=spec['source_url'],
            records=records,
        )
        self._deduplicate_country_records(country)
        reconcile_country_university_coverage(
            country=country,
            authoritative_institution_count=auth_total,
            authoritative_source_name=spec['source_name'],
            authoritative_source_url=spec['source_url'],
        )

        job.status = DiscoveryJob.STATUS_SUCCESS if records else DiscoveryJob.STATUS_PARTIAL
        job.authoritative_total = auth_total
        job.created_count = created
        job.updated_count = updated
        job.duplicate_count = duplicates
        job.report_notes = (
            f'Parsed {len(records)} official records from {spec["source_name"]}. '
            f'Created: {created}, Updated: {updated}, Already canonical/duplicates: {duplicates}.'
        )
        job.finished_at = timezone.now()
        job.save()
        return job

    def discover_country_full_automated(self, country, resolve_domains_limit=80, verify_domains_limit=25):
        """
        End-to-end zero-manual-entry country pipeline:
        1. Discover institutions from official national registries
        2. Resolve missing official websites & ROR metadata automatically
        3. Verify official domains, navigation maps, campuses, and local logos
        """
        job = self.discover_country(country)
        website_res = {'updated_websites': 0, 'imported_directory_courses': 0}
        if resolve_domains_limit > 0:
            website_res = self.enrich_country_websites_and_directories(
                country, limit=resolve_domains_limit
            )
        verified_ok = 0
        logos_cached = 0
        if verify_domains_limit > 0:
            from django.db.models import Q
            pending = (
                University.objects.filter(country=country, is_active=True)
                .exclude(official_website='')
                .filter(
                    Q(last_verified_date__isnull=True)
                    | Q(logo_status__in=('', University.LOGO_MISSING, University.LOGO_REMOTE_ONLY))
                )
                .order_by('last_verified_date', 'name')[:verify_domains_limit]
            )
            for uni in pending:
                v_res = OfficialDomainVerificationService.verify_university_website(uni, fetcher=self.fetcher)
                if v_res.get('verified'):
                    verified_ok += 1
                    if 'logo_storage_path' in (v_res.get('updated_fields') or []):
                        logos_cached += 1
        cov = reconcile_country_university_coverage(country)
        return {
            'country': country.name,
            'discovery_job_status': job.status,
            'created': job.created_count,
            'updated': job.updated_count,
            'websites_resolved': website_res.get('updated_websites', 0),
            'directory_courses': website_res.get('imported_directory_courses', 0),
            'domains_verified': verified_ok,
            'logos_cached': logos_cached,
            'discovered_total': cov.discovered_university_count,
        }

    def enrich_country_websites_and_directories(self, country, limit=50):
        """
        Resolve official university domains/websites, cities, local names, and
        directory-level MQA/CICIC metadata from permitted official sources.
        """
        updated_unis = 0
        imported_courses = 0
        iso_code = COUNTRY_ISO_MAP.get(country.name)

        # 1. Fetch national directory detail pages (CICIC Canada & MQA Malaysia)
        if country.name in ('Canada', 'Malaysia'):
            qs = (
                University.objects.filter(country=country, is_active=True)
                .exclude(recognition_source_url='')
                .filter(official_website='')
                .order_by('id')[:limit]
            )
            for uni in qs:
                res = self._safe_get(uni.recognition_source_url)
                if res.status != 200 or not res.body:
                    continue
                if country.name == 'Canada':
                    ext_links = re.findall(r'<a[^>]+href=["\'](https?://[^"\']+)["\']', res.body, re.I)
                    homepage = ''
                    intl_url = ''
                    for href in ext_links:
                        low = href.lower()
                        if any(
                            skip in low
                            for skip in (
                                'cicic', 'cicdi', 'canalliance', 'cmec', 'educanada', 'enic-naric',
                                'facebook', 'twitter', 'x.com', 'linkedin', 'youtube', 'instagram',
                                'w3.org', 'google', 'jsdelivr', 'bootstrap', 'cdnjs', 'jquery',
                                '.css', '.js', '.png', '.jpg',
                            )
                        ):
                            continue
                        if 'international' in low and not intl_url:
                            intl_url = href
                        elif not homepage:
                            homepage = href
                    changed = []
                    if homepage:
                        try:
                            safe_hp = validate_public_https_url(homepage, resolve_dns=False)
                            uni.official_website = safe_hp
                            uni.official_domain = canonical_domain(safe_hp)
                            uni.verification_status = University.VERIF_DOMAIN_VERIFIED
                            changed.extend(['official_website', 'official_domain', 'verification_status'])
                        except ValidationError:
                            pass
                    if intl_url and not uni.international_page_url:
                        uni.international_page_url = intl_url[:500]
                        changed.append('international_page_url')
                    if changed:
                        uni.is_demo = False
                        changed.append('is_demo')
                        uni.save(update_fields=list(dict.fromkeys(changed)))
                        updated_unis += 1
                elif country.name == 'Malaysia':
                    # Use clean printable MQA table where available (contains Website : ... + full degree list)
                    print_url = uni.recognition_source_url
                    if 'KPList.cfm' in print_url and 'KPList_print.cfm' not in print_url:
                        print_url = print_url.replace('KPList.cfm', 'KPList_print.cfm')
                        print_res = self._safe_get(print_url)
                        if print_res.status == 200 and print_res.body:
                            res = print_res

                    site_match = re.search(
                        r'Website\s*(?:<[^>]*>|\s|:)*\s*(https?://[a-z0-9.-]+\.[a-z]{2,}[^\s<"\']*|(?:www\.)?[a-z0-9.-]+\.(?:edu\.my|com\.my|org\.my|edu|my)[^\s<"\']*)',
                        res.body,
                        re.I,
                    )
                    cand_sites = []
                    if site_match:
                        cand_sites.append(site_match.group(1).strip())
                    cand_sites.extend(re.findall(r'href=["\'](https?://[^"\']+)["\']', res.body, re.I))
                    for href in cand_sites:
                        low = href.lower()
                        if any(
                            skip in low
                            for skip in ('mqa.gov', 'malaysia.gov', 'dynamicdrive', 'javascriptkit', 'histats', 'w3.org', 'google')
                        ):
                            continue
                        if not href.startswith(('http://', 'https://')):
                            href = 'https://' + href.lstrip('/')
                        cand = href.replace('http://', 'https://', 1) if href.startswith('http://') else href
                        try:
                            safe_hp = validate_public_https_url(cand, resolve_dns=False)
                            uni.official_website = safe_hp
                            uni.official_domain = canonical_domain(safe_hp)
                            uni.verification_status = University.VERIF_DOMAIN_VERIFIED
                            uni.is_demo = False
                            uni.save(update_fields=['official_website', 'official_domain', 'verification_status', 'is_demo'])
                            updated_unis += 1
                            break
                        except ValidationError:
                            continue

                    # Parse MQA-accredited full Bachelor's / Master's qualification rows
                    from core.course_discovery import _SimplePageParser, _clean_lines

                    mp = _SimplePageParser()
                    mp.feed(res.body)
                    mp.close()
                    lines = _clean_lines(mp.text_chunks)
                    start_idx = next((i for i, l in enumerate(lines) if 'NAME OF QUALIFICATION' in l), 0)
                    for idx_ln in range(start_idx, len(lines)):
                        ln = lines[idx_ln]
                        low_p = ln.lower()
                        if len(ln) < 6 or 'name of qualification' in low_p:
                            continue
                        if any(skip in low_p for skip in ('diploma', 'certificate', 'foundation', 'doctor', 'phd', 'advanced diploma')):
                            continue
                        if re.match(r"^(bachelor(?:'s)?|sarjana muda|bsc|beng|bba)\b", low_p):
                            deg = Course.DEGREE_BACHELORS
                        elif re.match(r"^(master(?:'s)?|sarjana|msc|mba|meng)\b", low_p) and 'sarjana muda' not in low_p:
                            deg = Course.DEGREE_MASTERS
                        else:
                            continue
                        next_code = ''
                        if idx_ln + 1 < len(lines) and lines[idx_ln + 1].startswith('(') and lines[idx_ln + 1].endswith(')'):
                            next_code = lines[idx_ln + 1].strip('()')[:64]
                        _, created_c = Course.objects.get_or_create(
                            university=uni,
                            degree_level=deg,
                            program_code=next_code,
                            defaults={
                                'name': ln[:255],
                                'official_course_name': ln[:255],
                                'official_source_url': print_url[:200],
                                'verification_date': date.today(),
                                'is_verified': True,
                                'is_approved': True,
                                'is_demo': False,
                                'is_active': True,
                            },
                        ) if next_code else Course.objects.get_or_create(
                            university=uni,
                            degree_level=deg,
                            program_code='',
                            name=ln[:255],
                            defaults={
                                'official_course_name': ln[:255],
                                'official_source_url': print_url[:200],
                                'verification_date': date.today(),
                                'is_verified': True,
                                'is_approved': True,
                                'is_demo': False,
                                'is_active': True,
                            },
                        )
                        if created_c:
                            imported_courses += 1

        # 2. Query open Research Organization Registry (ROR v2, CC0) for verified missing domains/aliases/cities
        if iso_code:
            from django.db.models import F
            pending_qs = list(
                University.objects.filter(country=country, is_active=True, official_website='')
                .order_by(F('qs_ranking').asc(nulls_last=True), 'id')
            )
            if pending_qs:
                by_key = {}
                for u in pending_qs:
                    by_key[u.canonical_key or University.build_canonical_key(u.name)] = u
                    if u.canonical_name:
                        by_key.setdefault(University.build_canonical_key(u.canonical_name), u)
                    for al in u.aliases.all():
                        by_key.setdefault(al.normalized_alias, u)

                def _apply_ror_item(item, target_map):
                    nonlocal updated_unis
                    names = [n.get('value', '') for n in (item.get('names') or []) if n.get('value')]
                    keys = [University.build_canonical_key(n) for n in names]
                    matched_u = next((target_map[k] for k in keys if k in target_map), None)
                    if not matched_u:
                        return
                    links = [
                        l.get('value', '')
                        for l in (item.get('links') or [])
                        if l.get('type') == 'website' and l.get('value')
                    ]
                    website = ''
                    for raw_w in links:
                        cand_w = raw_w.replace('http://', 'https://', 1) if raw_w.startswith('http://') else raw_w
                        try:
                            website = validate_public_https_url(cand_w, resolve_dns=False)
                            break
                        except ValidationError:
                            continue
                    changed = []
                    if website:
                        matched_u.official_website = website
                        matched_u.official_domain = canonical_domain(website)
                        matched_u.verification_status = University.VERIF_DOMAIN_VERIFIED
                        matched_u.is_demo = False
                        changed.extend(['official_website', 'official_domain', 'verification_status', 'is_demo'])
                    locs = item.get('locations') or []
                    if locs:
                        geo = locs[0].get('geonames_details') or {}
                        if geo.get('name') and not matched_u.city:
                            matched_u.city = geo['name'][:120]
                            changed.append('city')
                        if geo.get('country_subdivision_name') and not matched_u.state_province:
                            matched_u.state_province = geo['country_subdivision_name'][:120]
                            changed.append('state_province')
                    for n_obj in item.get('names') or []:
                        if n_obj.get('lang') == 'ko' and not matched_u.local_name:
                            matched_u.local_name = n_obj['value'][:255]
                            changed.append('local_name')
                    if changed:
                        matched_u.save(update_fields=list(dict.fromkeys(changed)))
                        updated_unis += 1
                    for alias_txt in names:
                        norm = University.build_canonical_key(alias_txt)
                        if norm and norm != matched_u.canonical_key:
                            UniversityAlias.objects.get_or_create(
                                university=matched_u,
                                normalized_alias=norm,
                                defaults={'alias_name': alias_txt[:255]},
                            )
                    for k_del, u_val in list(target_map.items()):
                        if u_val.pk == matched_u.pk:
                            target_map.pop(k_del, None)

                # First target prioritized pending universities via ROR query (no restrictive types:education filter)
                for ranked_u in [u for u in pending_qs if u.qs_ranking is not None][:80] + [u for u in pending_qs if u.qs_ranking is None][:max(0, limit)]:
                    ukey = ranked_u.canonical_key or University.build_canonical_key(ranked_u.name)
                    if ukey not in by_key:
                        continue
                    q_url = f'https://api.ror.org/v2/organizations?query={quote_plus(ranked_u.name)}&filter=country.country_code:{iso_code}'
                    q_res = self.fetcher(q_url)
                    if q_res.status == 200 and q_res.body:
                        try:
                            for itm in (json.loads(q_res.body).get('items') or [])[:5]:
                                _apply_ror_item(itm, by_key)
                        except json.JSONDecodeError:
                            pass

                # Paginate country ROR feed for remaining universities
                page = 1
                while by_key and page <= 20:
                    ror_url = f'https://api.ror.org/v2/organizations?filter=country.country_code:{iso_code}&page={page}'
                    r_res = self.fetcher(ror_url)
                    if r_res.status != 200 or not r_res.body:
                        break
                    try:
                        payload = json.loads(r_res.body)
                    except json.JSONDecodeError:
                        break
                    items = payload.get('items') or []
                    if not items:
                        break
                    for item in items:
                        _apply_ror_item(item, by_key)
                    meta = payload.get('number_of_results') or 0
                    if page * 20 >= meta:
                        break
                    page += 1

        reconcile_country_university_coverage(country)
        return {'updated_websites': updated_unis, 'imported_directory_courses': imported_courses}


class UniversityDataCollector:
    """Orchestrates domain/logo verification and official course catalogue sync for a university."""

    @staticmethod
    def collect_for_university(university, max_pages=15, fetcher=None, sync_courses=True, auto_publish=True):
        domain_result = OfficialDomainVerificationService.verify_university_website(
            university,
            fetcher=fetcher,
        )
        sync_run = None
        if sync_courses and university.official_website:
            sync_run = run_university_discovery_sync(
                university=university,
                fetcher=fetcher,
                max_pages=max_pages,
                auto_publish=auto_publish,
            )
        reconcile_country_university_coverage(university.country)
        return {'domain_verification': domain_result, 'course_sync_run': sync_run}
