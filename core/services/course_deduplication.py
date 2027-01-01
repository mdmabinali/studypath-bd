"""Canonical course identity, non-destructive deduplication, and defensive API deduplicator."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from django.db import transaction


HUB_URL_MARKERS = (
    '/graduate-programs',
    '/study/courses/list',
    '/study/masters/courses/list',
    '/study/undergraduate/courses',
    '/study/undergraduate/education',
    '/study/mba-programmes',
    '/study-levels-explained',
    'eakrkplist_print.cfm',
    '/course-search',
    '/programmes',
    '/programs-and-courses',
)

DEGREE_TYPE_PATTERNS = [
    ('mba', r'\bm\.?b\.?a\.?\b|master\s+(?:of|in)\s+business\s+administration'),
    ('mpa', r'\bm\.?p\.?a\.?\b|master\s+of\s+public\s+administration'),
    ('mpp', r'\bm\.?p\.?p\.?\b|master\s+of\s+public\s+policy'),
    ('mph', r'\bm\.?p\.?h\.?\b|master\s+of\s+public\s+health'),
    ('meng', r'\bm\.?eng\.?\b|master\s+of\s+engineering'),
    ('masc', r'\bm\.?a\.?sc\.?\b|master\s+of\s+applied\s+science'),
    ('mres', r'\bm\.?res\.?\b|master\s+of\s+research'),
    ('mphil', r'\bm\.?phil\.?\b|master\s+of\s+philosophy'),
    ('llm', r'\bll\.?m\.?\b|master\s+of\s+laws'),
    ('med', r'\bm\.?ed\.?\b|master\s+of\s+education'),
    ('march', r'\bm\.?arch\.?\b|master\s+of\s+architecture'),
    ('msc', r'\bm\.?sc\.?\b|\bm\.?s\.?\b|\(msc\)|\(ms\)|master\s+of\s+science'),
    ('ma', r'\bm\.?a\.?\b|\(ma\)|master\s+of\s+arts'),
    ('bba', r'\bb\.?b\.?a\.?\b|bachelor\s+of\s+business\s+administration'),
    ('beng', r'\bb\.?eng\.?\b|bachelor\s+of\s+engineering'),
    ('bsc', r'\bb\.?sc\.?\b|\bb\.?s\.?\b|\(bsc\)|\(bs\)|bachelor\s+of\s+science'),
    ('ba', r'\bb\.?a\.?\b|\(ba\)|bachelor\s+of\s+arts'),
    ('llb', r'\bll\.?b\.?\b|bachelor\s+of\s+laws'),
    ('bcom', r'\bb\.?com\.?\b|bachelor\s+of\s+commerce'),
    ('barch', r'\bb\.?arch\.?\b|bachelor\s+of\s+architecture'),
    ('bed', r'\bb\.?ed\.?\b|bachelor\s+of\s+education'),
]

_COMPILED_DEGREE_TYPE_PATTERNS = [
    (tag, re.compile(pattern, re.I)) for tag, pattern in DEGREE_TYPE_PATTERNS
]
_RE_STRIP_FAV = re.compile(r'^\s*favourite\s+', re.I)
_RE_STRIP_YRS = re.compile(r'\s+\d+\s+\d+\s*(?:yrs?|years?)\s+(?:ft|pt)\b.*$', re.I)
_RE_STRIP_ONLINE = re.compile(r'\s+this\s+course\s+is\s+available\s+online.*$', re.I)
_RE_STRIP_LEARN = re.compile(r'\s+learn\s+more\s*$', re.I)
_RE_PAREN_TAG = re.compile(
    r'\([^)]*(?:\b(?:ma|msc|ms|mba|mpa|mpp|mph|meng|masc|mres|mphil|llm|med|march|bsc|ba|beng|bba|llb|bcom)\b)[^)]*\)',
    re.I,
)
_RE_PROG_SUFFIX = re.compile(r'\bprogram(?:me)?\s*$', re.I)
_RE_DEG_LONG = re.compile(
    r'\b(?:master|masters|bachelor|bachelors)(?:\'s)?\s+(?:of|in)\s+'
    r'(?:business\s+administration|public\s+administration|public\s+policy|public\s+health|'
    r'applied\s+science|arts|science|engineering|laws|education|architecture|research|philosophy|commerce)\s*(?:in\s+|[-:]\s*)?',
    re.I,
)
_RE_DEG_SHORT = re.compile(
    r'\b(?:m\.?b\.?a\.?|m\.?p\.?a\.?|m\.?p\.?p\.?|m\.?p\.?h\.?|m\.?eng\.?|m\.?a\.?sc\.?|m\.?res\.?|m\.?phil\.?|ll\.?m\.?|m\.?ed\.?|m\.?arch\.?|m\.?sc\.?|m\.?a\.?|b\.?b\.?a\.?|b\.?eng\.?|b\.?sc\.?|b\.?a\.?|ll\.?b\.?|b\.?com\.?|b\.?arch\.?|b\.?ed\.?)\b',
    re.I,
)
_RE_CAT_PREFIX = re.compile(r'^\s*(?:[0-9]{2,3}[a-z]|[a-z][0-9][a-z0-9])\s+', re.I)
_RE_HONS = re.compile(r'\bhons\b')
_RE_AI = re.compile(r'\bai\b')
_RE_ML = re.compile(r'\bml\b')
_RE_IN_WITH = re.compile(r'\b(?:in|with)\b')
_RE_NON_WORD = re.compile(r'[^\w]+', re.UNICODE)
_RE_MULTI_SPACE = re.compile(r'\s+')
_RE_SLASHES = re.compile(r'/+')


@lru_cache(maxsize=16384)
def extract_degree_type_tag(name: str, explicit_degree_type: str = '') -> str:
    combined = f'{explicit_degree_type or ""} {name or ""}'.lower().replace('\u2019', "'")
    for tag, pattern in _COMPILED_DEGREE_TYPE_PATTERNS:
        if pattern.search(combined):
            return tag
    return ''


@lru_cache(maxsize=16384)
def normalize_course_title(name: str, explicit_degree_type: str = '') -> tuple[str, str]:
    """Return (degree_type_tag, normalized_subject_title) handling common variations cleanly."""
    raw = (name or '').strip()
    raw = raw.replace('\u2019', "'").replace('\u2018', "'").replace('\u2013', '-').replace('\u2014', '-')
    # Strip scraped card chrome like "Favourite Bachelor of Christian Studies 7 3 yrs FT ... Learn more"
    raw = _RE_STRIP_FAV.sub('', raw)
    raw = _RE_STRIP_YRS.sub('', raw)
    raw = _RE_STRIP_ONLINE.sub('', raw)
    raw = _RE_STRIP_LEARN.sub('', raw)

    deg_tag = extract_degree_type_tag(raw, explicit_degree_type)

    cleaned = raw.lower()
    cleaned = _RE_PAREN_TAG.sub(' ', cleaned)
    cleaned = _RE_PROG_SUFFIX.sub('', cleaned)
    cleaned = _RE_DEG_LONG.sub(' ', cleaned)
    cleaned = _RE_DEG_SHORT.sub(' ', cleaned)
    cleaned = cleaned.replace('&', ' and ')
    cleaned = _RE_CAT_PREFIX.sub('', cleaned)
    cleaned = _RE_HONS.sub('honours', cleaned)
    cleaned = _RE_AI.sub('artificial intelligence', cleaned)
    cleaned = _RE_ML.sub('machine learning', cleaned)
    cleaned = _RE_IN_WITH.sub(' ', cleaned)
    cleaned = _RE_NON_WORD.sub(' ', cleaned).replace('_', ' ')
    cleaned = _RE_MULTI_SPACE.sub(' ', cleaned).strip()
    if not cleaned and deg_tag:
        cleaned = deg_tag
    return deg_tag, cleaned


@lru_cache(maxsize=16384)
def canonicalize_course_url(url: str) -> str:
    raw = (url or '').strip()
    if not raw:
        return ''
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        return ''
    netloc = parsed.netloc.lower()
    if netloc.startswith('www.'):
        netloc = netloc[4:]
    path = _RE_SLASHES.sub('/', parsed.path or '/').rstrip('/') or '/'
    drop_params = {'utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content', 'fbclid', 'gclid', 'ref'}
    kept_q = [
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in drop_params
    ]
    query = urlencode(sorted(kept_q))
    return urlunparse(('https', netloc, path, '', query, ''))


def is_detail_course_url(canonical_url: str, university=None) -> bool:
    if not canonical_url:
        return False
    low = canonical_url.lower()
    if any(marker in low for marker in HUB_URL_MARKERS):
        return False
    if university is not None:
        uni_home = canonicalize_course_url(getattr(university, 'official_website', '') or '')
        uni_cat = canonicalize_course_url(getattr(university, 'course_catalogue_url', '') or '')
        if canonical_url in (uni_home, uni_cat):
            return False
    return True


def course_completeness_score(course) -> tuple:
    deferred = course.get_deferred_fields() if hasattr(course, 'get_deferred_fields') else set()
    has_code = 1 if 'program_code' not in deferred and (course.program_code or '').strip() else 0
    has_detail = (
        1
        if 'official_source_url' not in deferred
        and is_detail_course_url(canonicalize_course_url(course.official_source_url), getattr(course, 'university', None))
        else 0
    )
    detail_score = sum([
        2 if 'tuition_fee' not in deferred and course.tuition_fee is not None else 0,
        2 if 'min_ielts_overall' not in deferred and course.min_ielts_overall is not None else 0,
        1 if 'min_pte_overall' not in deferred and course.min_pte_overall is not None else 0,
        2 if 'academic_background_requirements' not in deferred and (course.academic_background_requirements or '').strip() else 0,
        1 if 'intake' not in deferred and (course.intake or '').strip() else 0,
        1 if 'duration' not in deferred and (course.duration or '').strip() else 0,
        1 if 'course_overview' not in deferred and (course.course_overview or '').strip() else 0,
        1
        if (
            ('min_bachelor_cgpa' not in deferred and course.min_bachelor_cgpa is not None)
            or ('min_hsc_gpa' not in deferred and course.min_hsc_gpa is not None)
        )
        else 0,
    ])
    # Penalize noisy scraped UI chrome names ("Favourite ... Learn more")
    clean_title_bonus = 0 if re.search(r'^(?:favourite\s+)|learn\s+more$', course.name or '', re.I) else 1
    verified_ord = course.verification_date.toordinal() if getattr(course, 'verification_date', None) else 0
    return (
        1 if (course.is_active and course.is_approved) else 0,
        clean_title_bonus,
        has_code,
        has_detail,
        detail_score,
        verified_ord,
        -(course.pk or 0),
    )


def _degree_types_compatible(tag_a: str, tag_b: str) -> bool:
    if not tag_a or not tag_b:
        return True
    return tag_a == tag_b


def _url_base_title(norm_title: str) -> str:
    """Strip Honours/Specialisation marker ONLY when two rows share the exact same canonical detail URL."""
    base = re.sub(r'\b(?:honours|specialisation|specialization|external|pre registration)\b', ' ', norm_title or '')
    return re.sub(r'\s+', ' ', base).strip() or (norm_title or '')


def _compute_dedup_key_list(course) -> list[tuple]:
    """Return candidate identity keys for a course, keeping distinct degree types/campuses separate."""
    keys = []
    uni_id = course.university_id
    level = course.degree_level
    deg_tag, norm_title = normalize_course_title(course.name, getattr(course, 'degree_type', ''))
    code = (course.program_code or '').strip().lower()
    campus = (course.campus or '').strip().lower()
    mode = (course.study_mode or '').strip().lower()
    spec = (course.specialization or '').strip().lower()
    can_url = canonicalize_course_url(course.official_source_url)
    has_detail_url = is_detail_course_url(can_url, getattr(course, 'university', None))

    if code:
        keys.append(('code', uni_id, level, code))
    if has_detail_url and norm_title:
        # Individual detail URL + normalized base title; distinct degree types handled via _degree_types_compatible
        keys.append(('detail_url_title', uni_id, level, can_url, norm_title, campus, mode))
    if norm_title:
        keys.append(('title_deg', uni_id, level, deg_tag, norm_title, campus, mode, spec))
    return keys


def deduplicate_courses_in_memory(courses: list) -> list:
    """
    Fast deterministic defensive deduplication for API responses and university evaluations.
    Never drops genuinely distinct degree types (e.g. MA Religion vs MSc Religion).
    """
    if len(courses) <= 1:
        return list(courses)

    # Sort best canonical candidate first
    ranked = sorted(courses, key=course_completeness_score, reverse=True)
    kept = []
    seen_codes = set()
    seen_url_titles = defaultdict(list)  # (uni_id, level, can_url, norm_title, campus, mode) -> [(deg_tag, course)]
    seen_title_deg = set()

    for c in ranked:
        if getattr(c, 'is_duplicate_merged', False):
            continue
        uni_id = c.university_id
        level = c.degree_level
        deg_tag, norm_title = normalize_course_title(c.name, getattr(c, 'degree_type', ''))
        code = (c.program_code or '').strip().lower()
        campus = (c.campus or '').strip().lower()
        mode = (c.study_mode or '').strip().lower()
        spec = (c.specialization or '').strip().lower()
        can_url = canonicalize_course_url(c.official_source_url)
        has_detail = is_detail_course_url(can_url, getattr(c, 'university', None))

        if code:
            ck = (uni_id, level, code)
            if ck in seen_codes:
                continue
            seen_codes.add(ck)

        if has_detail and norm_title:
            uk = (uni_id, level, can_url, _url_base_title(norm_title), campus, mode)
            prior_tags = seen_url_titles.get(uk, [])
            if any(_degree_types_compatible(deg_tag, p_tag) for p_tag in prior_tags):
                continue
            seen_url_titles[uk].append(deg_tag)

        if norm_title:
            tk = (uni_id, level, deg_tag, norm_title, campus, mode, spec)
            if tk in seen_title_deg:
                continue
            seen_title_deg.add(tk)

        kept.append(c)

    return kept


def find_existing_course_duplicate(university, degree_level: str, name: str, program_code: str = '', source_url: str = '', campus: str = '', study_mode: str = ''):
    """Ingestion-time duplicate lookup matching code, canonical detail URL + compatible degree, or normalized title."""
    from core.models import Course

    qs = Course.objects.filter(university=university, degree_level=degree_level, is_duplicate_merged=False)
    code = (program_code or '').strip()
    if code:
        hit = qs.filter(program_code__iexact=code).first()
        if hit:
            return hit

    deg_tag, norm_title = normalize_course_title(name)
    can_url = canonicalize_course_url(source_url)
    has_detail = is_detail_course_url(can_url, university)

    candidates = list(qs.only('id', 'name', 'degree_type', 'official_source_url', 'program_code', 'campus', 'study_mode', 'specialization'))
    url_base = _url_base_title(norm_title)
    for c in candidates:
        c_tag, c_norm = normalize_course_title(c.name, c.degree_type)
        if not norm_title:
            continue
        if (c.campus or '').strip().lower() != (campus or '').strip().lower():
            continue
        if (c.study_mode or '').strip().lower() != (study_mode or '').strip().lower():
            continue
        if has_detail and _url_base_title(c_norm) == url_base and canonicalize_course_url(c.official_source_url) == can_url and _degree_types_compatible(deg_tag, c_tag):
            return c
        if c_norm == norm_title and deg_tag == c_tag:
            return c
    return None


def audit_and_merge_duplicates(apply: bool = False) -> dict:
    """
    Audit active Course records across all 6 countries for confirmed duplicates.
    When apply=True, non-destructively merges duplicate records into their canonical course
    without deleting historical rows or losing verified fields/provenance.
    """
    from core.models import AcademicRequirement, Course, EligibilityResult, FieldProvenance

    active = list(
        Course.objects.filter(is_active=True, is_approved=True, is_duplicate_merged=False)
        .select_related('university')
        .order_by('university_id', 'degree_level', 'id')
    )

    by_uni = defaultdict(list)
    for c in active:
        by_uni[c.university_id].append(c)

    duplicate_groups = []
    merged_count = 0

    for uni_id, courses in by_uni.items():
        ranked = sorted(courses, key=course_completeness_score, reverse=True)
        canonicals = []
        group_map = {}  # canonical_id -> [dup_courses]

        for c in ranked:
            deg_tag, norm_title = normalize_course_title(c.name, c.degree_type)
            code = (c.program_code or '').strip().lower()
            can_url = canonicalize_course_url(c.official_source_url)
            has_detail = is_detail_course_url(can_url, c.university)
            campus = (c.campus or '').strip().lower()
            mode = (c.study_mode or '').strip().lower()
            spec = (c.specialization or '').strip().lower()

            matched_canon = None
            for k in canonicals:
                if k.degree_level != c.degree_level:
                    continue
                k_code = (k.program_code or '').strip().lower()
                if code and k_code and code == k_code:
                    matched_canon = k
                    break
                k_tag, k_norm = normalize_course_title(k.name, k.degree_type)
                if not norm_title:
                    continue
                if (k.campus or '').strip().lower() != campus or (k.study_mode or '').strip().lower() != mode:
                    continue
                if (
                    has_detail
                    and _url_base_title(k_norm) == _url_base_title(norm_title)
                    and canonicalize_course_url(k.official_source_url) == can_url
                    and _degree_types_compatible(deg_tag, k_tag)
                ):
                    matched_canon = k
                    break
                if k_norm == norm_title and deg_tag == k_tag and (k.specialization or '').strip().lower() == spec:
                    matched_canon = k
                    break

            if matched_canon is not None:
                group_map.setdefault(matched_canon.pk, [matched_canon]).append(c)
            else:
                canonicals.append(c)

        for canon_id, members in group_map.items():
            if len(members) > 1:
                canon = members[0]
                dups = members[1:]
                group_hash = hashlib.sha1(f'{uni_id}:{canon.pk}'.encode('utf-8')).hexdigest()[:16]
                duplicate_groups.append({
                    'university': canon.university.name,
                    'canonical_id': canon.pk,
                    'canonical_name': canon.name,
                    'duplicate_ids': [d.pk for d in dups],
                    'duplicate_names': [d.name for d in dups],
                    'group_id': group_hash,
                })
                if apply:
                    with transaction.atomic():
                        c_tag, c_norm = normalize_course_title(canon.name, canon.degree_type)
                        canon_changed = []
                        if not canon.normalized_course_title:
                            canon.normalized_course_title = c_norm[:255]
                            canon_changed.append('normalized_course_title')
                        can_url = canonicalize_course_url(canon.official_source_url)
                        if can_url and not canon.canonical_course_url:
                            canon.canonical_course_url = can_url[:500]
                            canon_changed.append('canonical_course_url')
                        if canon.deduplication_group_id != group_hash:
                            canon.deduplication_group_id = group_hash
                            canon_changed.append('deduplication_group_id')

                        for dup in dups:
                            for fill_field in (
                                'program_code', 'tuition_fee', 'currency', 'tuition_academic_year',
                                'tuition_fee_period', 'min_ielts_overall', 'min_pte_overall',
                                'min_hsc_gpa', 'min_bachelor_cgpa', 'academic_background_requirements',
                                'intake', 'duration', 'faculty_department', 'campus', 'study_mode',
                            ):
                                if getattr(canon, fill_field) in (None, '') and getattr(dup, fill_field) not in (None, ''):
                                    setattr(canon, fill_field, getattr(dup, fill_field))
                                    if fill_field not in canon_changed:
                                        canon_changed.append(fill_field)

                            # Preserve any AcademicRequirement / FieldProvenance rows from duplicate onto canonical
                            for ar in AcademicRequirement.objects.filter(course=dup):
                                if not AcademicRequirement.objects.filter(course=canon, applicant_country=ar.applicant_country).exists():
                                    ar.course = canon
                                    ar.save(update_fields=['course'])
                            for fp in FieldProvenance.objects.filter(course=dup):
                                if not FieldProvenance.objects.filter(course=canon, field_name=fp.field_name).exists():
                                    fp.course = canon
                                    fp.save(update_fields=['course'])
                            EligibilityResult.objects.filter(course=dup).delete()

                            d_tag, d_norm = normalize_course_title(dup.name, dup.degree_type)
                            dup.canonical_course = canon
                            dup.is_duplicate_merged = True
                            dup.is_active = False
                            dup.deduplication_group_id = group_hash
                            dup.normalized_course_title = d_norm[:255]
                            dup.canonical_course_url = canonicalize_course_url(dup.official_source_url)[:500]
                            dup.save(update_fields=[
                                'canonical_course', 'is_duplicate_merged', 'is_active',
                                'deduplication_group_id', 'normalized_course_title',
                                'canonical_course_url', 'updated_at',
                            ])
                            merged_count += 1

                        if canon_changed:
                            canon.save(update_fields=canon_changed + ['updated_at'])

    return {
        'total_active_scanned': len(active),
        'duplicate_groups_found': len(duplicate_groups),
        'duplicate_rows_detected': sum(len(g['duplicate_ids']) for g in duplicate_groups),
        'duplicate_rows_merged': merged_count,
        'sample_groups': duplicate_groups[:25],
    }
