from decimal import Decimal
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import Prefetch, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.utils.cache import patch_cache_control
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .course_discovery import run_university_discovery_sync
from .eligibility import (
    ADMISSION_DISCLAIMER,
    NO_ENGLISH_NOTICE,
    STATUS_ELIGIBLE,
    STATUS_IMPROVEMENT_REQUIRED,
    STATUS_INSUFFICIENT_INFO,
    STATUS_NOT_ELIGIBLE,
    STATUS_POTENTIALLY_ELIGIBLE,
    STATUS_PRIORITY,
    STATUS_PROFILE_INCOMPLETE,
    UniversityMatchingService,
    persist_profile_eligibility_results,
)
from .forms import StudentProfileForm
from .models import (
    AcademicRequirement,
    Campus,
    Country,
    CountryDiscoveryCoverage,
    Course,
    CrawlQueueTask,
    DiscoveryJob,
    EnglishRequirement,
    Scholarship,
    SourceCheckLog,
    SourceSyncRun,
    StudentProfile,
    SubjectTaxonomy,
    SynchronizationJob,
    SyncSettings,
    University,
    UniversityAdmissionPolicy,
    FieldProvenance,
)
from .qs_rankings import sync_qs_rankings
from .services.course_deduplication import deduplicate_courses_in_memory
from .services.subject_taxonomy import get_subject_suggestions
from .services.university_discovery import UniversityDataCollector, UniversityDiscoveryService

SESSION_PROFILE_KEY = 'student_profile_id'
ALLOWED_SCREENS = {'home', 'form', 'countries'}
PUBLIC_CATALOG_CACHE_KEY = 'studypath_public_catalog_v1'
PUBLIC_COUNTRIES_CACHE_KEY = 'studypath_public_countries_v1'
PUBLIC_CATALOG_VERSION_KEY = 'studypath_catalog_version_v1'
PUBLIC_CATALOG_CACHE_TTL = 300
PERSONALIZED_CACHE_TTL = 180


def _get_catalog_cache_version():
    ver = cache.get(PUBLIC_CATALOG_VERSION_KEY)
    if ver is None:
        ver = 1
        cache.set(PUBLIC_CATALOG_VERSION_KEY, ver, None)
    return ver


_COUNTRY_SNAPSHOT_MEM = {}


def _json_personalized_response(payload):
    """Return personalized JSON strictly isolated per session cookie and never publicly cached."""
    resp = JsonResponse(payload)
    resp['Vary'] = 'Cookie'
    patch_cache_control(resp, private=True, no_cache=True, no_store=True, max_age=0)
    return resp


def _profile_cache_token(student_profile):
    if student_profile is None:
        return 'anon'
    ts = int(student_profile.updated_at.timestamp() * 1000000) if student_profile.updated_at else 0
    sig = '|'.join([
        str(student_profile.pk or ''),
        str(ts),
        str(student_profile.study_level or ''),
        str(student_profile.ssc_gpa or ''),
        str(student_profile.hsc_gpa or ''),
        str(student_profile.bachelor_cgpa or ''),
        str(student_profile.bachelor_passing_year or ''),
        str(student_profile.bachelor_subject_normalized or student_profile.bachelor_subject_raw or ''),
        str(student_profile.ielts_overall or ''),
        str(student_profile.pte_overall or ''),
    ])
    return f'u{student_profile.pk or 0}_{hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16]}'


def invalidate_public_catalog_cache():
    cache.delete(PUBLIC_CATALOG_CACHE_KEY)
    cache.delete(PUBLIC_COUNTRIES_CACHE_KEY)
    _SUMMARY_SNAPSHOT_MEM.clear()
    _COUNTRY_SNAPSHOT_MEM.clear()
    ver = cache.get(PUBLIC_CATALOG_VERSION_KEY) or 1
    cache.set(PUBLIC_CATALOG_VERSION_KEY, int(ver) + 1, None)


_WHITE_LOGO_HINT_RE = re.compile(r'(?:[-_]white(?:[-_.]|$)|mono[_-]white|white[_-]header|white[_-]text|[-_]light\.)', re.I)


def _hex_is_light(color_token):
    tok = color_token.strip().lower()
    if tok in ('white', '#fff', '#ffffff', '#fefefe', '#fafafa', '#f8f8f8', '#f4b142'):
        return True
    if not tok.startswith('#'):
        return False
    hex_part = tok[1:]
    if len(hex_part) == 3:
        hex_part = ''.join(ch * 2 for ch in hex_part)
    if len(hex_part) < 6:
        return False
    try:
        r, g, b = int(hex_part[0:2], 16), int(hex_part[2:4], 16), int(hex_part[4:6], 16)
    except ValueError:
        return False
    luminance = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0
    return luminance >= 0.72


@lru_cache(maxsize=512)
def _resolve_logo_surface(logo_url, raw_logo_url=''):
    """Detect light/white-only SVG or white-brand PNG/JPG assets so UI renders a dark container without altering logos."""
    val = (logo_url or '').strip()
    raw = (raw_logo_url or '').strip()
    if _WHITE_LOGO_HINT_RE.search(val) or _WHITE_LOGO_HINT_RE.search(raw):
        return 'dark'
    if not val.lower().endswith('.svg') or '/logos/' not in val:
        return 'light'
    rel = val.split('/logos/', 1)[-1].split('?', 1)[0].strip('/\\')
    if not rel or '..' in rel:
        return 'light'
    candidates = [
        Path(settings.BASE_DIR) / 'static' / 'core' / 'logos' / rel,
        Path(settings.STATIC_ROOT) / 'core' / 'logos' / rel if getattr(settings, 'STATIC_ROOT', None) else None,
    ]
    for path in candidates:
        if path and path.exists() and path.is_file():
            try:
                txt = path.read_text(encoding='utf-8', errors='ignore')
            except OSError:
                return 'light'
            fills = {
                m.lower()
                for m in re.findall(
                    r'(?:fill|stroke)\s*[:=]\s*["\']?\s*(#[0-9a-fA-F]{3,8}|white|black|none)',
                    txt,
                    re.I,
                )
                if m.lower() != 'none'
            }
            if fills and all(_hex_is_light(f) for f in fills):
                return 'dark'
            if not fills and ('#fff' in txt.lower() or '#ffffff' in txt.lower()):
                return 'dark'
            return 'light'
    return 'light'


def _applicable_application_portal_url(url, degree_level='', course_name=''):
    """Suppress degree-mismatched or accommodation URLs (e.g. honours-only portal on Master's view)."""
    val = (url or '').strip()
    if not val:
        return ''
    low = val.lower()
    if '/accommodation' in low:
        return ''
    title_low = (course_name or '').lower()
    deg_low = (degree_level or '').lower()
    if re.search(r'/(?:phd|doctorate|hdr|higher-degree-research|apply-research-degree)(?:/|$|\?)', low):
        if deg_low in ('bachelors', 'masters'):
            return ''
    if re.search(r'/(?:honours|honors)(?:/|$|\?)', low):
        if deg_low == 'masters' or (title_low and 'honour' not in title_low and 'honor' not in title_low):
            return ''
    if deg_low == 'bachelors' and re.search(r'/(?:masters?|postgraduate|apply-postgraduate)(?:/|$|\?)', low):
        return ''
    if deg_low == 'masters' and re.search(r'/(?:undergraduate|apply-undergraduate)(?:/|$|\?)', low):
        return ''
    return val


def _get_countries_data():
    cached = cache.get(PUBLIC_COUNTRIES_CACHE_KEY)
    if cached is not None:
        return cached
    data = [
        {
            'id': c.name,
            'slug': c.slug,
            'label': c.short_label,
            'flag': c.flag_emoji,
            'flag_url': _country_flag_url(c),
        }
        for c in Country.objects.filter(is_active=True).order_by('display_order', 'name')
    ]
    cache.set(PUBLIC_COUNTRIES_CACHE_KEY, data, PUBLIC_CATALOG_CACHE_TTL)
    return data


def _build_slim_catalog_shell():
    return {
        'countries': _get_countries_data(),
        'universities': [],
        'no_english_notice': NO_ENGLISH_NOTICE,
        'admission_disclaimer': ADMISSION_DISCLAIMER,
    }


def _get_session_profile(request):
    """Return the StudentProfile linked to the current Django session, if any."""
    profile_id = request.session.get(SESSION_PROFILE_KEY)
    if not profile_id:
        return None
    profile = StudentProfile.objects.filter(pk=profile_id).first()
    if profile is None:
        request.session.pop(SESSION_PROFILE_KEY, None)
    return profile


def _serialize_profile(profile):
    """Serialize session-owned profile fields for UI rendering without exposing DB IDs."""
    return {
        'has_profile': True,
        'first_name': profile.first_name,
        'last_name': profile.last_name,
        'name': profile.full_name,
        'mobile': profile.mobile,
        'email': profile.email,
        'ssc_gpa': f'{profile.ssc_gpa:.2f}',
        'ssc_passing_year': str(profile.ssc_passing_year),
        'hsc_gpa': f'{profile.hsc_gpa:.2f}',
        'hsc_passing_year': str(profile.hsc_passing_year),
        'bachelor_cgpa': f'{profile.bachelor_cgpa:.2f}' if profile.bachelor_cgpa is not None else '',
        'bachelor_passing_year': (
            str(profile.bachelor_passing_year) if profile.bachelor_passing_year is not None else ''
        ),
        'bachelor_subject_raw': profile.bachelor_subject_raw,
        'bachelor_subject_normalized': profile.bachelor_subject_normalized,
        'bachelor_subject_discipline': (
            profile.bachelor_subject_taxonomy.discipline
            if profile.bachelor_subject_taxonomy_id
            else ''
        ),
        'bachelor_subject_match_confidence': profile.bachelor_subject_match_confidence,
        'ielts_overall': f'{profile.ielts_overall:.1f}' if profile.ielts_overall is not None else '',
        'pte_overall': str(profile.pte_overall) if profile.pte_overall is not None else '',
        'has_english_test': profile.has_english_test,
        'study_level': profile.study_level,
    }


COUNTRY_FLAG_CODES = {
    'australia': 'au',
    'united-kingdom': 'gb',
    'canada': 'ca',
    'new-zealand': 'nz',
    'malaysia': 'my',
    'south-korea': 'kr',
}


def _country_flag_url(country):
    code = COUNTRY_FLAG_CODES.get(country.slug) or COUNTRY_FLAG_CODES.get(
        country.name.lower().replace(' ', '-')
    )
    if code:
        return static(f'core/flags/{code}.svg')
    return ''


def _serialize_scholarship(scholarship):
    return {
        'id': scholarship.pk,
        'course_id': scholarship.course_id,
        'name': scholarship.name,
        'amount_or_percentage': scholarship.amount_or_percentage,
        'eligibility_criteria': scholarship.eligibility_criteria,
        'min_gpa_cgpa': f'{scholarship.min_gpa_cgpa:.2f}' if scholarship.min_gpa_cgpa is not None else '',
        'grading_scale': scholarship.grading_scale,
        'deadline': scholarship.deadline,
        'benefits': scholarship.benefits,
        'official_website': scholarship.official_website,
        'verification_date': scholarship.verification_date.isoformat() if scholarship.verification_date else '',
    }


def _serialize_course(course, university_scholarships=None, eligibility=None):
    """Serialize a Course record with empty strings for unverified/unavailable fields."""
    course_scholarships = [
        _serialize_scholarship(s)
        for s in (university_scholarships or [])
        if s.course_id in (None, course.pk)
    ]
    return {
        'id': course.pk,
        'name': course.name,
        'program_code': course.program_code,
        'degree_level': course.degree_level,
        'degree_label': course.get_degree_level_display(),
        'faculty_department': course.faculty_department,
        'course_overview': course.course_overview,
        'study_mode': course.study_mode,
        'teaching_language': (
            eligibility.get('effective_teaching_language')
            if eligibility and (not course.teaching_language or course.teaching_language == 'Unknown')
            else (course.teaching_language or 'Unknown')
        ),
        'tuition_fee': (
            f'{course.tuition_fee:,.2f}'
            if course.tuition_fee is not None
            else (
                f"{Decimal(eligibility['effective_tuition_fee']):,.2f}"
                if eligibility and eligibility.get('effective_tuition_fee')
                else ''
            )
        ),
        'semester_tuition_fee': (
            f'{course.semester_tuition_fee:,.2f}'
            if course.semester_tuition_fee is not None
            else (
                f"{Decimal(eligibility['effective_semester_tuition_fee']):,.2f}"
                if eligibility and eligibility.get('effective_semester_tuition_fee')
                else ''
            )
        ),
        'currency': course.currency or (eligibility.get('effective_tuition_currency', '') if eligibility else ''),
        'tuition_academic_year': course.tuition_academic_year,
        'tuition_fee_period': course.tuition_fee_period,
        'total_program_fee': (
            f'{course.total_program_fee:,.2f}'
            if course.total_program_fee is not None
            else (
                f"{Decimal(eligibility['effective_total_program_fee']):,.2f}"
                if eligibility and eligibility.get('effective_total_program_fee')
                else ''
            )
        ),
        'additional_mandatory_fees': course.additional_mandatory_fees,
        'application_fee': course.application_fee,
        'initial_deposit': course.initial_deposit,
        'toefl_requirement': course.toefl_requirement,
        'duolingo_requirement': course.duolingo_requirement,
        'topik_requirement': course.topik_requirement,
        'tuition_source_url': course.tuition_source_url,
        'duration': course.duration,
        'campus': course.campus,
        'intake': course.intake,
        'application_opening_date': course.application_opening_date,
        'application_deadline': course.application_deadline,
        'min_ielts_overall': f'{course.min_ielts_overall:.1f}' if course.min_ielts_overall is not None else '',
        'min_ielts_listening': (
            f'{course.min_ielts_listening:.1f}' if course.min_ielts_listening is not None else ''
        ),
        'min_ielts_reading': f'{course.min_ielts_reading:.1f}' if course.min_ielts_reading is not None else '',
        'min_ielts_writing': f'{course.min_ielts_writing:.1f}' if course.min_ielts_writing is not None else '',
        'min_ielts_speaking': (
            f'{course.min_ielts_speaking:.1f}' if course.min_ielts_speaking is not None else ''
        ),
        'ielts_test_type': course.ielts_test_type,
        'min_pte_overall': str(course.min_pte_overall) if course.min_pte_overall is not None else '',
        'min_pte_band_notes': course.min_pte_band_notes,
        'moi_policy': course.moi_policy,
        'moi_policy_label': course.get_moi_policy_display(),
        'moi_notes': course.moi_notes,
        'moi_source_url': course.moi_source_url,
        'min_ssc_gpa': f'{course.min_ssc_gpa:.2f}' if course.min_ssc_gpa is not None else '',
        'min_hsc_gpa': f'{course.min_hsc_gpa:.2f}' if course.min_hsc_gpa is not None else '',
        'min_bachelor_cgpa': f'{course.min_bachelor_cgpa:.2f}' if course.min_bachelor_cgpa is not None else '',
        'min_gpa_cgpa': f'{course.min_gpa_cgpa:.2f}' if course.min_gpa_cgpa is not None else '',
        'grading_scale': course.grading_scale,
        'academic_background_requirements': course.academic_background_requirements,
        'subject_prerequisites': course.subject_prerequisites,
        'additional_requirements': course.additional_requirements,
        'scholarship_details': course.scholarship_details,
        'scholarships': course_scholarships,
        'official_source_url': course.official_source_url,
        'entry_requirements_source_url': course.entry_requirements_source_url,
        'english_requirements_source_url': course.english_requirements_source_url,
        'scholarship_source_url': course.scholarship_source_url,
        'application_portal_url': _applicable_application_portal_url(
            course.application_portal_url,
            degree_level=course.degree_level,
            course_name=course.name,
        ),
        'verification_date': course.verification_date.isoformat() if course.verification_date else '',
        'is_verified': course.is_verified,
        'is_demo': course.is_demo,
        'eligibility': eligibility,
    }


def _serialize_university_dict(u, relevant_courses, scholarships, campuses, uni_rec, include_courses=True, target_degree=''):
    course_evals = uni_rec['course_evaluations'] if uni_rec else {}
    aliases = [a.alias_name for a in getattr(u, 'all_aliases', [])]
    resolved_logo = static(u.logo_storage_path) if getattr(u, 'logo_storage_path', '') else u.logo_url
    data = {
        'id': u.slug,
        'name': u.name,
        'local_name': u.local_name,
        'aliases': aliases,
        'country': u.country.name,
        'country_label': u.country.short_label,
        'location': u.campus_location,
        'city': u.city,
        'state_province': u.state_province,
        'logo_url': resolved_logo,
        'logo_surface': _resolve_logo_surface(resolved_logo, raw_logo_url=u.logo_url),
        'official_website': u.official_website,
        'official_domain': u.official_domain,
        'admission_website': u.admission_website,
        'international_page_url': u.international_page_url,
        'application_portal_url': _applicable_application_portal_url(
            u.application_portal_url,
            degree_level=target_degree,
        ),
        'recognition_source_name': u.recognition_source_name,
        'recognition_source_url': u.recognition_source_url,
        'qs_ranking': u.qs_ranking,
        'qs_rank_display': u.qs_rank_display or (f'#{u.qs_ranking}' if u.qs_ranking else ''),
        'qs_ranking_year': u.qs_ranking_year,
        'qs_source_url': u.qs_source_url,
        'qs_last_checked_at': u.qs_last_checked_at.isoformat() if u.qs_last_checked_at else '',
        'ranking_status': u.ranking_status,
        'last_verified_date': u.last_verified_date.isoformat() if u.last_verified_date else '',
        'recognition_status': u.recognition_status,
        'verification_status': u.verification_status,
        'is_demo': u.is_demo,
        'relevant_courses_count': len(relevant_courses),
        'total_available_count': uni_rec.get('total_available_count', len(relevant_courses)) if uni_rec else len(relevant_courses),
        'verified_matches_count': uni_rec.get('verified_matches_count', 0) if uni_rec else 0,
        'potential_matches_count': uni_rec.get('potential_matches_count', 0) if uni_rec else 0,
        'profile_incomplete_count': uni_rec.get('profile_incomplete_count', 0) if uni_rec else 0,
        'requirements_not_met_count': uni_rec.get('requirements_not_met_count', 0) if uni_rec else 0,
        'insufficient_info_count': uni_rec.get('insufficient_info_count', 0) if uni_rec else 0,
        'campuses': [
            {
                'name': camp.name,
                'city': camp.city,
                'state_province': camp.state_province,
                'is_main': camp.is_main,
            }
            for camp in campuses
        ],
        'scholarships': [_serialize_scholarship(s) for s in scholarships],
        'recommendation': {
            'overall_status': uni_rec['overall_status'],
            'match_status': uni_rec.get('match_status', ''),
            'status_label': uni_rec['status_label'],
            'total_available_count': uni_rec.get('total_available_count', len(relevant_courses)),
            'verified_matches_count': uni_rec.get('verified_matches_count', 0),
            'potential_matches_count': uni_rec.get('potential_matches_count', 0),
            'profile_incomplete_count': uni_rec.get('profile_incomplete_count', 0),
            'requirements_not_met_count': uni_rec.get('requirements_not_met_count', 0),
            'insufficient_info_count': uni_rec.get('insufficient_info_count', 0),
            'priority_courses_count': uni_rec['priority_courses_count'],
            'matching_courses_count': uni_rec.get('matching_courses_count', 0),
            'matched_courses_count': uni_rec.get('matched_courses_count', 0),
            'verification_courses_count': uni_rec.get('verification_courses_count', 0),
            'total_courses_count': uni_rec['total_courses_count'],
            'eligible_count': uni_rec['eligible_count'],
            'potentially_eligible_count': uni_rec['potentially_eligible_count'],
        }
        if uni_rec
        else None,
    }
    if include_courses:
        ordered_courses = list(relevant_courses)
        if course_evals:
            ordered_courses.sort(
                key=lambda c: (
                    0 if course_evals.get(c.pk, {}).get('result_group') == 'matched' else 1,
                    STATUS_PRIORITY.get(course_evals.get(c.pk, {}).get('overall_status'), 9),
                    -(course_evals.get(c.pk, {}).get('subject_score', 0)),
                    c.name.lower(),
                )
            )
        data['courses'] = [
            _serialize_course(
                course,
                university_scholarships=scholarships,
                eligibility=course_evals.get(course.pk),
            )
            for course in ordered_courses
        ]
    return data


def _show_university(courses, recommendation):
    """Use the same post-filter courses as the detail list, including partial records."""
    return bool(courses if recommendation is None else recommendation['retained_courses'])


def _build_catalog_payload(student_profile=None, persist_eligibility=False, only_with_courses=False):
    """
    Fetch active Countries, Universities, Courses, and Scholarships from DB (no student PII).
    When student_profile is provided, applies strict backend degree-level filtering
    (Bachelor's-only or Master's-only) and computes per-course/per-university eligibility.
    """
    if student_profile is None and not only_with_courses:
        cached = cache.get(PUBLIC_CATALOG_CACHE_KEY)
        if cached is not None:
            return cached

    countries_qs = Country.objects.filter(is_active=True)
    target_degree = student_profile.study_level if student_profile is not None else None
    courses_qs = Course.objects.filter(is_active=True, is_approved=True, is_duplicate_merged=False)
    if target_degree is not None:
        courses_qs = courses_qs.filter(degree_level=target_degree)
    courses_qs = courses_qs.prefetch_related(
        Prefetch(
            'academic_requirements',
            queryset=AcademicRequirement.objects.all(),
            to_attr='prefetched_academic_requirements',
        )
    ).order_by('degree_level', 'name')

    active_courses_prefetch = Prefetch(
        'courses',
        queryset=courses_qs,
        to_attr='active_courses',
    )
    active_scholarships_prefetch = Prefetch(
        'scholarships',
        queryset=Scholarship.objects.filter(is_active=True).order_by('name'),
        to_attr='active_scholarships',
    )
    campuses_prefetch = Prefetch(
        'campuses',
        queryset=Campus.objects.order_by('-is_main', 'name'),
        to_attr='all_campuses',
    )
    universities_qs = University.objects.filter(is_active=True, country__is_active=True)
    if only_with_courses:
        course_q = Q(courses__is_active=True, courses__is_approved=True, courses__is_duplicate_merged=False)
        if target_degree is not None:
            course_q &= Q(courses__degree_level=target_degree)
        universities_qs = universities_qs.filter(course_q).distinct()
    universities_qs = (
        universities_qs.select_related('country')
        .prefetch_related(
            active_courses_prefetch,
            active_scholarships_prefetch,
            campuses_prefetch,
            Prefetch(
                'english_requirements',
                queryset=EnglishRequirement.objects.filter(verification_status='VERIFIED'),
                to_attr='prefetched_english_requirements',
            ),
            Prefetch(
                'admission_policies',
                queryset=UniversityAdmissionPolicy.objects.filter(is_active=True, verification_status='VERIFIED'),
                to_attr='prefetched_admission_policies',
            ),
            'aliases',
        )
        .order_by('name')
    )

    countries_data = [
        {
            'id': c.name,
            'slug': c.slug,
            'label': c.short_label,
            'flag': c.flag_emoji,
            'flag_url': _country_flag_url(c),
        }
        for c in countries_qs
    ]

    evaluated_pairs = []
    universities_entries = []

    for u in universities_qs:
        scholarships = getattr(u, 'active_scholarships', [])
        campuses = getattr(u, 'all_campuses', [])
        u.all_aliases = list(u.aliases.all())
        relevant_courses = getattr(u, 'active_courses', [])
        uni_rec = (
            UniversityMatchingService.match_university(
                student_profile,
                u,
                relevant_courses,
                scholarships=scholarships,
            )
            if student_profile is not None
            else None
        )
        retained_courses = (
            uni_rec['retained_courses']
            if uni_rec is not None
            else deduplicate_courses_in_memory(relevant_courses)
        )
        if (student_profile is not None or only_with_courses) and not _show_university(retained_courses, uni_rec):
            continue
        course_evals = uni_rec['course_evaluations'] if uni_rec else {}

        if student_profile is not None:
            for c in retained_courses:
                if c.pk in course_evals:
                    evaluated_pairs.append((c, course_evals[c.pk]))

        uni_dict = _serialize_university_dict(
            u,
            relevant_courses=retained_courses,
            scholarships=scholarships,
            campuses=campuses,
            uni_rec=uni_rec,
            include_courses=True,
        )
        sort_key = uni_rec['sort_key'] if uni_rec else (0, 0, 0, 0, u.qs_ranking or 999999, u.name.lower())
        universities_entries.append((sort_key, uni_dict))

    if student_profile is not None:
        universities_entries.sort(key=lambda item: item[0])
        if persist_eligibility and evaluated_pairs:
            persist_profile_eligibility_results(student_profile, evaluated_pairs)

    payload = {
        'countries': countries_data,
        'universities': [item[1] for item in universities_entries],
        'no_english_notice': NO_ENGLISH_NOTICE,
        'admission_disclaimer': ADMISSION_DISCLAIMER,
    }
    if student_profile is None and not only_with_courses:
        cache.set(PUBLIC_CATALOG_CACHE_KEY, payload, PUBLIC_CATALOG_CACHE_TTL)
    return payload


@never_cache
def home(request):
    """Render StudyPath BD with the session profile and lightweight country metadata (no bulk catalog dump)."""
    student_profile = _get_session_profile(request)
    form = StudentProfileForm(instance=student_profile)
    active_screen = request.session.pop('active_screen', 'home')
    if active_screen not in ALLOWED_SCREENS:
        active_screen = 'home'
    return render(
        request,
        'core/index.html',
        {
            'form': form,
            'student_profile': student_profile,
            'active_screen': active_screen,
            'subject_suggestions': get_subject_suggestions('', limit=80),
            'catalog_data': _build_slim_catalog_shell(),
        },
    )


@require_GET
@never_cache
def universities_api(request, country_slug=None):
    """
    Server-side paginated, searchable, strict profile-matched country university listing.
    Excludes universities without relevant degree-level courses or matching/conditional courses.
    """
    student_profile = _get_session_profile(request)
    country_param = (country_slug or request.GET.get('country') or '').strip()
    search_q = (request.GET.get('q') or request.GET.get('search') or '').strip()
    match_status_filter = (request.GET.get('matchStatus') or '').strip().lower()
    subject_filter = (request.GET.get('subjectArea') or '').strip()
    ranking_sort = (request.GET.get('rankingSort') or '').strip().lower()

    try:
        page_num = max(1, int(request.GET.get('page') or 1))
    except ValueError:
        page_num = 1
    try:
        page_size = max(1, min(50, int(request.GET.get('page_size') or request.GET.get('pageSize') or 12)))
    except ValueError:
        page_size = 12

    target_degree = student_profile.study_level if student_profile is not None else (
        request.GET.get('degreeLevel') or Course.DEGREE_BACHELORS
    ).strip().lower()
    if target_degree not in (Course.DEGREE_BACHELORS, Course.DEGREE_MASTERS):
        target_degree = Course.DEGREE_BACHELORS

    catalog_ver = _get_catalog_cache_version()
    raw_key = '|'.join([
        str(catalog_ver),
        _profile_cache_token(student_profile),
        country_param.lower(),
        search_q.lower(),
        match_status_filter,
        subject_filter.lower(),
        ranking_sort,
        target_degree,
        str(page_num),
        str(page_size),
    ])
    uni_list_cache_key = f'studypath_unis_visible_{hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]}'
    cached_payload = cache.get(uni_list_cache_key)
    if cached_payload is not None:
        return _json_personalized_response(cached_payload)

    country_key = re.sub(r'[^a-z0-9_-]+', '-', country_param.lower()).strip('-')
    cached_country_unis = None
    country_snap_sig = None
    if country_key:
        from django.db.models import Count, Max
        c_stats = Course.objects.filter(
            is_active=True,
            is_approved=True,
            is_duplicate_merged=False,
            degree_level=target_degree,
            university__is_active=True,
            university__country__is_active=True,
        ).filter(
            Q(university__country__name__iexact=country_param) | Q(university__country__slug__iexact=country_param)
        ).aggregate(cnt=Count('id'), max_id=Max('id'), max_upd=Max('updated_at'))
        p_cnt = UniversityAdmissionPolicy.objects.filter(is_active=True, verification_status='VERIFIED').count()
        country_snap_sig = (catalog_ver, country_key, target_degree, c_stats['cnt'], c_stats['max_id'], str(c_stats['max_upd'] or ''), p_cnt)
        cached_country_unis = _COUNTRY_SNAPSHOT_MEM.get(country_snap_sig)

    if cached_country_unis is None:
        courses_qs = Course.objects.filter(
            is_active=True,
            is_approved=True,
            is_duplicate_merged=False,
            degree_level=target_degree,
        ).defer(
            'required_documents',
            'scholarship_details',
            'additional_mandatory_fees',
            'application_portal_url',
            'scholarship_source_url',
            'official_course_name',
            'application_opening_date',
            'application_deadline',
            'initial_deposit',
            'application_fee',
            'credit_requirements',
        ).prefetch_related(
            Prefetch(
                'academic_requirements',
                queryset=AcademicRequirement.objects.all(),
                to_attr='prefetched_academic_requirements',
            )
        ).order_by('name')

        unis_qs = University.objects.filter(
            is_active=True,
            country__is_active=True,
            courses__is_active=True,
            courses__is_approved=True,
            courses__is_duplicate_merged=False,
            courses__degree_level=target_degree,
        ).distinct()
        if country_param:
            unis_qs = unis_qs.filter(
                Q(country__name__iexact=country_param) | Q(country__slug__iexact=country_param)
            )
        unis_qs = list(
            unis_qs.select_related('country')
            .prefetch_related(
                Prefetch('courses', queryset=courses_qs, to_attr='active_courses'),
                Prefetch(
                    'scholarships',
                    queryset=Scholarship.objects.filter(is_active=True).order_by('name'),
                    to_attr='active_scholarships',
                ),
                Prefetch(
                    'campuses',
                    queryset=Campus.objects.order_by('-is_main', 'name'),
                    to_attr='all_campuses',
                ),
                Prefetch(
                    'english_requirements',
                    queryset=EnglishRequirement.objects.filter(verification_status='VERIFIED'),
                    to_attr='prefetched_english_requirements',
                ),
                Prefetch(
                    'admission_policies',
                    queryset=UniversityAdmissionPolicy.objects.filter(is_active=True, verification_status='VERIFIED'),
                    to_attr='prefetched_admission_policies',
                ),
                'aliases',
            )
            .order_by('name')
        )
        for u in unis_qs:
            u.all_aliases = list(u.aliases.all())
            u.active_courses = deduplicate_courses_in_memory(getattr(u, 'active_courses', []))
        if country_key and country_snap_sig is not None:
            if len(_COUNTRY_SNAPSHOT_MEM) >= 16:
                _COUNTRY_SNAPSHOT_MEM.clear()
            _COUNTRY_SNAPSHOT_MEM[country_snap_sig] = unis_qs
    else:
        unis_qs = cached_country_unis

    search_low = search_q.lower()
    subject_low = subject_filter.lower()
    ranked_items = []
    for u in unis_qs:
        scholarships = getattr(u, 'active_scholarships', ())
        campuses = getattr(u, 'all_campuses', ())
        if not hasattr(u, 'all_aliases'):
            u.all_aliases = list(u.aliases.all())
        if search_low:
            haystack = ' '.join([
                u.name or '',
                u.local_name or '',
                u.city or '',
                u.state_province or '',
                u.campus_location or '',
                ' '.join(a.alias_name for a in u.all_aliases),
            ]).lower()
            if search_low not in haystack:
                continue
        relevant_courses = getattr(u, 'active_courses', ())
        if subject_low:
            relevant_courses = [
                c for c in relevant_courses
                if subject_low in (c.subject_area or '').lower() or subject_low in (c.name or '').lower()
            ]
        if not relevant_courses:
            continue

        uni_rec = (
            UniversityMatchingService.match_university(
                student_profile,
                u,
                relevant_courses,
                scholarships=scholarships,
                lightweight=True,
            )
            if student_profile is not None
            else None
        )
        retained_courses = (
            uni_rec['retained_courses']
            if uni_rec is not None
            else relevant_courses
        )
        if not _show_university(retained_courses, uni_rec):
            continue

        if match_status_filter and match_status_filter != 'all' and uni_rec:
            if uni_rec['overall_status'] != match_status_filter and uni_rec.get('match_status') != match_status_filter:
                continue

        if ranking_sort == 'qs':
            sort_key = (u.qs_ranking if u.qs_ranking is not None else 999999, u.name.lower())
        else:
            sort_key = uni_rec['sort_key'] if uni_rec else (0, 0, 0, 0, u.qs_ranking or 999999, u.name.lower())
        ranked_items.append((sort_key, u, retained_courses, scholarships, campuses, uni_rec))

    ranked_items.sort(key=lambda row: row[0])
    paginator = Paginator(ranked_items, page_size)
    page_obj = paginator.get_page(page_num)

    results = [
        _serialize_university_dict(
            u,
            relevant_courses=relevant_courses,
            scholarships=scholarships,
            campuses=campuses,
            uni_rec=uni_rec,
            include_courses=False,
            target_degree=target_degree,
        )
        for _, u, relevant_courses, scholarships, campuses, uni_rec in page_obj.object_list
    ]

    payload = {
        'ok': True,
        'country': country_param,
        'study_level': target_degree,
        'page': page_obj.number,
        'page_size': page_size,
        'total_pages': paginator.num_pages,
        'total_count': paginator.count,
        'has_next': page_obj.has_next(),
        'has_prev': page_obj.has_previous(),
        'no_english_notice': NO_ENGLISH_NOTICE,
        'results': results,
    }
    cache.set(uni_list_cache_key, payload, PERSONALIZED_CACHE_TTL)
    return _json_personalized_response(payload)


@require_GET
@never_cache
def university_detail_api(request, slug):
    """Return full details and profile-filtered courses for one University on demand."""
    student_profile = _get_session_profile(request)
    target_degree = student_profile.study_level if student_profile is not None else None
    courses_qs = Course.objects.filter(is_active=True, is_approved=True, is_duplicate_merged=False)
    if target_degree is not None:
        courses_qs = courses_qs.filter(degree_level=target_degree)
    courses_qs = courses_qs.prefetch_related(
        Prefetch(
            'academic_requirements',
            queryset=AcademicRequirement.objects.all(),
            to_attr='prefetched_academic_requirements',
        )
    ).order_by('degree_level', 'name')

    uni = get_object_or_404(
        University.objects.select_related('country').prefetch_related(
            Prefetch('courses', queryset=courses_qs, to_attr='active_courses'),
            Prefetch(
                'scholarships',
                queryset=Scholarship.objects.filter(is_active=True).order_by('name'),
                to_attr='active_scholarships',
            ),
            Prefetch(
                'campuses',
                queryset=Campus.objects.order_by('-is_main', 'name'),
                to_attr='all_campuses',
            ),
            Prefetch(
                'english_requirements',
                queryset=EnglishRequirement.objects.filter(verification_status='VERIFIED'),
                to_attr='prefetched_english_requirements',
            ),
            Prefetch(
                'admission_policies',
                queryset=UniversityAdmissionPolicy.objects.filter(is_active=True, verification_status='VERIFIED'),
                to_attr='prefetched_admission_policies',
            ),
            'aliases',
        ),
        slug=slug,
        is_active=True,
        country__is_active=True,
    )
    scholarships = getattr(uni, 'active_scholarships', [])
    campuses = getattr(uni, 'all_campuses', [])
    uni.all_aliases = list(uni.aliases.all())
    relevant_courses = getattr(uni, 'active_courses', [])
    uni_rec = (
        UniversityMatchingService.match_university(
            student_profile,
            uni,
            relevant_courses,
            scholarships=scholarships,
        )
        if student_profile is not None
        else None
    )
    retained_courses = (
        uni_rec['retained_courses']
        if uni_rec is not None
        else deduplicate_courses_in_memory(relevant_courses)
    )
    include_courses = request.GET.get('include_courses', '1') != '0'
    return JsonResponse({
        'ok': True,
        'university': _serialize_university_dict(
            uni,
            relevant_courses=retained_courses,
            scholarships=scholarships,
            campuses=campuses,
            uni_rec=uni_rec,
            include_courses=include_courses,
            target_degree=target_degree or '',
        ),
        'no_english_notice': NO_ENGLISH_NOTICE,
        'admission_disclaimer': ADMISSION_DISCLAIMER,
    })


_SUMMARY_SNAPSHOT_MEM = {}


@require_GET
@never_cache
def recommendations_summary_api(request):
    """
    Lightweight country-wise summary for Screen 8 ('Find your course automatically')
    without serializing thousands of individual course objects over the network.
    """
    student_profile = _get_session_profile(request)
    target_degree = student_profile.study_level if student_profile is not None else Course.DEGREE_BACHELORS
    catalog_ver = _get_catalog_cache_version()
    summary_cache_key = (
        f'studypath_rec_summary_visible_v{catalog_ver}_{_profile_cache_token(student_profile)}_{target_degree}'
    )
    cached_summary = cache.get(summary_cache_key)
    if cached_summary is not None:
        return _json_personalized_response(cached_summary)

    from django.db.models import Count, Max
    c_stats = Course.objects.filter(
        is_active=True,
        is_approved=True,
        is_duplicate_merged=False,
        degree_level=target_degree,
        university__is_active=True,
        university__country__is_active=True,
    ).aggregate(cnt=Count('id'), max_id=Max('id'), max_upd=Max('updated_at'))
    p_cnt = UniversityAdmissionPolicy.objects.filter(is_active=True, verification_status='VERIFIED').count()
    snap_sig = (catalog_ver, target_degree, c_stats['cnt'], c_stats['max_id'], str(c_stats['max_upd'] or ''), p_cnt)
    snap_marker_key = f'studypath_summary_snap_v{catalog_ver}_{target_degree}_{c_stats["cnt"]}_{c_stats["max_id"]}_{p_cnt}'
    snap = _SUMMARY_SNAPSHOT_MEM.get(snap_sig) if cache.get(snap_marker_key) else None
    if snap is None:
        countries_list = list(Country.objects.filter(is_active=True).order_by('display_order', 'name'))
        courses_list = list(
            Course.objects.filter(
                is_active=True,
                is_approved=True,
                is_duplicate_merged=False,
                degree_level=target_degree,
                university__is_active=True,
                university__country__is_active=True,
            ).defer(
                'required_documents',
                'scholarship_details',
                'additional_mandatory_fees',
                'application_portal_url',
                'scholarship_source_url',
                'official_course_name',
                'application_opening_date',
                'application_deadline',
                'initial_deposit',
                'application_fee',
                'credit_requirements',
            )
        )
        if courses_list:
            acad_by_course = {}
            for req in AcademicRequirement.objects.filter(
                course__degree_level=target_degree,
                course__is_active=True,
                course__is_approved=True,
                course__is_duplicate_merged=False,
            ):
                acad_by_course.setdefault(req.course_id, []).append(req)

            uni_ids = {c.university_id for c in courses_list}
            unis_by_id = {
                u.id: u
                for u in University.objects.filter(
                    id__in=uni_ids, is_active=True, country__is_active=True
                ).select_related('country')
            }
            eng_by_uni = {}
            for er in EnglishRequirement.objects.filter(university_id__in=uni_ids, verification_status='VERIFIED'):
                eng_by_uni.setdefault(er.university_id, []).append(er)
            pol_by_uni = {}
            for pol in UniversityAdmissionPolicy.objects.filter(
                university_id__in=uni_ids, is_active=True, verification_status='VERIFIED'
            ):
                pol_by_uni.setdefault(pol.university_id, []).append(pol)

            courses_by_uni = {}
            for c in courses_list:
                c.prefetched_academic_requirements = acad_by_course.get(c.pk, ())
                u = unis_by_id.get(c.university_id)
                if u is not None:
                    c.university = u
                    courses_by_uni.setdefault(u.id, []).append(c)

            for uid, u in unis_by_id.items():
                u.prefetched_english_requirements = eng_by_uni.get(uid, ())
                u.prefetched_admission_policies = pol_by_uni.get(uid, ())
                u.active_courses = deduplicate_courses_in_memory(courses_by_uni.get(uid, ()))
            unis_qs = list(unis_by_id.values())
        else:
            unis_qs = []
        snap = (countries_list, unis_qs)
        if len(_SUMMARY_SNAPSHOT_MEM) >= 6:
            _SUMMARY_SNAPSHOT_MEM.clear()
        _SUMMARY_SNAPSHOT_MEM[snap_sig] = snap
        cache.set(snap_marker_key, True, PUBLIC_CATALOG_CACHE_TTL)

    countries_list, unis_qs = snap

    by_country = {
        c.pk: {
            'id': c.name,
            'slug': c.slug,
            'label': c.short_label,
            'flag': c.flag_emoji,
            'flag_url': _country_flag_url(c),
            'universities_count': 0,
            'total_courses': 0,
            'eligible_courses': 0,
            'potential_courses': 0,
            'profile_incomplete_courses': 0,
            'verification_courses': 0,
            'requirements_not_met_courses': 0,
        }
        for c in countries_list
    }

    for u in unis_qs:
        bucket = by_country.get(u.country_id)
        if bucket is None:
            continue
        courses = getattr(u, 'active_courses', ())
        if not courses:
            continue
        if student_profile is not None:
            uni_rec = UniversityMatchingService.match_university(student_profile, u, courses, lightweight=True)
            retained = uni_rec['retained_courses']
        else:
            uni_rec = None
            retained = courses
        if not _show_university(retained, uni_rec):
            continue
        bucket['universities_count'] += 1
        bucket['total_courses'] += len(retained)
        if uni_rec is not None:
            bucket['eligible_courses'] += uni_rec['verified_matches_count']
            bucket['potential_courses'] += uni_rec['potential_matches_count']
            bucket['profile_incomplete_courses'] += uni_rec['profile_incomplete_count']
            bucket['verification_courses'] += uni_rec['insufficient_info_count']
            bucket['requirements_not_met_courses'] += uni_rec['requirements_not_met_count']

    payload = {
        'ok': True,
        'study_level': target_degree,
        'no_english_notice': NO_ENGLISH_NOTICE,
        'admission_disclaimer': ADMISSION_DISCLAIMER,
        'countries': [by_country[c.pk] for c in countries_list],
    }
    cache.set(summary_cache_key, payload, PERSONALIZED_CACHE_TTL)
    return _json_personalized_response(payload)


@require_GET
@never_cache
def catalog_api(request):
    """Return active countries, universities, and courses from DB as JSON (no student PII)."""
    return JsonResponse(_build_catalog_payload())


@require_GET
@never_cache
def recommendations_api(request):
    """Return session-personalized university and course eligibility recommendations."""
    student_profile = _get_session_profile(request)
    return _json_personalized_response(_build_catalog_payload(student_profile=student_profile))


@require_GET
@never_cache
def current_profile(request):
    """Return only the current visitor session's saved profile as JSON."""
    student_profile = _get_session_profile(request)
    if student_profile is None:
        return _json_personalized_response({'has_profile': False})
    return _json_personalized_response(_serialize_profile(student_profile))


@require_POST
@never_cache
def save_profile(request):
    """Create or update the current visitor session's StudentProfile securely."""
    existing_profile = _get_session_profile(request)
    form = StudentProfileForm(request.POST, instance=existing_profile)
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    if form.is_valid():
        saved_profile = form.save()
        request.session[SESSION_PROFILE_KEY] = saved_profile.pk
        request.session.modified = True
        slim_mode = request.GET.get('slim') == '1'
        if is_ajax:
            payload = {
                'ok': True,
                'profile': _serialize_profile(saved_profile),
                'redirect_screen': 'countries',
            }
            if not slim_mode:
                payload['catalog'] = _build_catalog_payload(
                    student_profile=saved_profile,
                    persist_eligibility=True,
                    only_with_courses=True,
                )
            return JsonResponse(payload)
        if not slim_mode:
            _build_catalog_payload(student_profile=saved_profile, persist_eligibility=True, only_with_courses=True)
        request.session['active_screen'] = 'countries'
        return redirect('core:home')

    if is_ajax:
        return JsonResponse(
            {
                'ok': False,
                'errors': form.errors.get_json_data(),
            },
            status=400,
        )

    return render(
        request,
        'core/index.html',
        {
            'form': form,
            'student_profile': existing_profile,
            'active_screen': 'form',
            'subject_suggestions': get_subject_suggestions('', limit=80),
            'catalog_data': _build_slim_catalog_shell(),
        },
        status=400,
    )


@require_http_methods(['GET', 'POST', 'PATCH'])
@never_cache
def api_profile(request):
    """Unified JSON profile API supporting GET, POST, and PATCH cleanly."""
    existing_profile = _get_session_profile(request)
    if request.method == 'GET':
        if existing_profile is None:
            return JsonResponse({'has_profile': False})
        return JsonResponse(_serialize_profile(existing_profile))

    payload = request.POST
    if not payload and request.body:
        try:
            body_json = json.loads(request.body.decode('utf-8'))
            if isinstance(body_json, dict):
                payload = body_json
        except Exception:
            payload = {}

    if request.method == 'PATCH' and existing_profile is not None:
        merged = {
            'first_name': existing_profile.first_name,
            'last_name': existing_profile.last_name,
            'mobile': existing_profile.mobile,
            'email': existing_profile.email,
            'ssc_gpa': str(existing_profile.ssc_gpa),
            'ssc_passing_year': str(existing_profile.ssc_passing_year),
            'hsc_gpa': str(existing_profile.hsc_gpa),
            'hsc_passing_year': str(existing_profile.hsc_passing_year),
            'bachelor_cgpa': str(existing_profile.bachelor_cgpa or ''),
            'bachelor_passing_year': str(existing_profile.bachelor_passing_year or ''),
            'bachelor_subject_raw': existing_profile.bachelor_subject_raw or '',
            'ielts_overall': str(existing_profile.ielts_overall or ''),
            'pte_overall': str(existing_profile.pte_overall or ''),
        }
        merged.update({k: v for k, v in payload.items() if v is not None})
        payload = merged

    form = StudentProfileForm(payload, instance=existing_profile)
    if form.is_valid():
        saved_profile = form.save()
        request.session[SESSION_PROFILE_KEY] = saved_profile.pk
        request.session.modified = True
        return JsonResponse({'ok': True, 'profile': _serialize_profile(saved_profile)})
    return JsonResponse({'ok': False, 'errors': form.errors.get_json_data()}, status=400)


@require_GET
@never_cache
def api_subjects_suggest(request):
    """Return searchable normalized subject/major suggestions."""
    query = (request.GET.get('q') or '').strip()
    return JsonResponse({'ok': True, 'suggestions': get_subject_suggestions(query, limit=30)})


@require_GET
@never_cache
def api_countries(request):
    """Return active countries with verified university and coverage counts in two batched queries."""
    cov_by_country = {
        cov.country_id: cov
        for cov in CountryDiscoveryCoverage.objects.filter(country__is_active=True)
    }
    rows = []
    for c in Country.objects.filter(is_active=True).order_by('display_order', 'name'):
        cov = cov_by_country.get(c.pk)
        rows.append({
            'id': c.name,
            'slug': c.slug,
            'label': c.short_label,
            'flag': c.flag_emoji,
            'flag_url': _country_flag_url(c),
            'discovered_universities': cov.discovered_university_count if cov else 0,
            'verified_domains': cov.verified_domain_count if cov else 0,
            'universities_with_courses': cov.universities_with_courses_count if cov else 0,
        })
    return JsonResponse({'ok': True, 'countries': rows})


@require_GET
@never_cache
def api_country_coverage(request, country_slug):
    """Return measured institutional discovery and course coverage for one country."""
    country = get_object_or_404(Country, slug=country_slug, is_active=True)
    cov = CountryDiscoveryCoverage.objects.filter(country=country).first()
    return JsonResponse({
        'ok': True,
        'country': country.name,
        'slug': country.slug,
        'official_institution_count': cov.authoritative_institution_count if cov else None,
        'official_source_url': cov.authoritative_source_url if cov else '',
        'discovered_universities': cov.discovered_university_count if cov else 0,
        'verified_universities': cov.verified_universities_count if cov else 0,
        'verified_domains': cov.verified_domain_count if cov else 0,
        'universities_with_courses': cov.universities_with_courses_count if cov else 0,
        'universities_with_requirements': cov.universities_with_requirements_count if cov else 0,
        'courses_total': cov.courses_total_count if cov else 0,
        'courses_with_tuition': cov.courses_with_tuition_count if cov else 0,
        'ranked_universities': cov.ranked_university_count if cov else 0,
        'unranked_universities': cov.unranked_university_count if cov else 0,
        'coverage_percent': cov.coverage_percent if cov else None,
        'last_reconciled_at': cov.last_reconciled_at.isoformat() if cov and cov.last_reconciled_at else '',
    })


@require_GET
@never_cache
def university_courses_api(request, slug):
    """Return paginated, searchable, strict degree-level matched courses for one University."""
    search_q = (request.GET.get('q') or request.GET.get('search') or '').strip()
    if settings.DEBUG:
        if request.COOKIES.get('__qa_sim_503') == '1':
            return JsonResponse({'ok': False, 'error': 'Simulated 503 for QA retry test.'}, status=503)
        if search_q == '__qa_sim_503':
            qa_tok = request.session.session_key or request.COOKIES.get('csrftoken') or request.META.get('REMOTE_ADDR', 'local')
            qa_key = f'__qa_sim_503_{qa_tok}'
            if not cache.get(qa_key):
                cache.set(qa_key, 1, 60)
                return JsonResponse({'ok': False, 'error': 'Simulated one-shot 503 for QA retry test.'}, status=503)
            cache.delete(qa_key)
            search_q = ''

    student_profile = _get_session_profile(request)
    target_degree = student_profile.study_level if student_profile is not None else None
    uni = get_object_or_404(
        University.objects.select_related('country').prefetch_related(
            Prefetch(
                'english_requirements',
                queryset=EnglishRequirement.objects.filter(verification_status='VERIFIED'),
                to_attr='prefetched_english_requirements',
            ),
            Prefetch(
                'admission_policies',
                queryset=UniversityAdmissionPolicy.objects.filter(is_active=True, verification_status='VERIFIED'),
                to_attr='prefetched_admission_policies',
            ),
        ),
        slug=slug,
        is_active=True,
        country__is_active=True,
    )
    courses_qs = (
        Course.objects.filter(
            university=uni,
            is_active=True,
            is_approved=True,
            is_duplicate_merged=False,
        )
        .select_related('university')
        .prefetch_related(
            Prefetch(
                'academic_requirements',
                queryset=AcademicRequirement.objects.all(),
                to_attr='prefetched_academic_requirements',
            )
        )
    )
    if target_degree is not None:
        courses_qs = courses_qs.filter(degree_level=target_degree)
    if search_q:
        courses_qs = courses_qs.filter(
            Q(name__icontains=search_q)
            | Q(program_code__icontains=search_q)
            | Q(faculty_department__icontains=search_q)
            | Q(subject_area__icontains=search_q)
        )
    courses_qs = courses_qs.order_by('name')
    scholarships = list(uni.scholarships.filter(is_active=True))
    courses_list = list(courses_qs)
    for c in courses_list:
        c.university = uni

    if student_profile is not None:
        uni_rec = UniversityMatchingService.match_university(student_profile, uni, courses_list, scholarships=scholarships)
        retained_items = [(c, uni_rec['course_evaluations'][c.pk]) for c in uni_rec['retained_courses']]
        total_available = uni_rec['total_available_count']
        verified_cnt = uni_rec['verified_matches_count']
        potential_cnt = uni_rec['potential_matches_count']
        incomplete_cnt = uni_rec['profile_incomplete_count']
        not_met_cnt = uni_rec['requirements_not_met_count']
        insufficient_cnt = uni_rec['insufficient_info_count']
        matched_count = uni_rec['matched_courses_count']
        verification_count = uni_rec['verification_courses_count']
    else:
        unique_courses = deduplicate_courses_in_memory(courses_list)
        retained_items = [(c, None) for c in unique_courses]
        total_available = len(unique_courses)
        verified_cnt = potential_cnt = incomplete_cnt = not_met_cnt = insufficient_cnt = matched_count = verification_count = 0

    retained_items.sort(
        key=lambda item: (
            0 if (item[1] and item[1].get('result_group') == 'matched') else 1,
            STATUS_PRIORITY.get(item[1]['overall_status'], 9) if item[1] else 0,
            -(item[1].get('subject_score', 0)) if item[1] else 0,
            item[0].name.lower(),
        )
    )

    try:
        page_size = max(1, min(50, int(request.GET.get('page_size') or 20)))
    except ValueError:
        page_size = 20
    paginator = Paginator(retained_items, page_size)
    page_obj = paginator.get_page(request.GET.get('page') or 1)
    course_rows = [
        _serialize_course(c, university_scholarships=scholarships, eligibility=ev)
        for c, ev in page_obj.object_list
    ]

    return _json_personalized_response({
        'ok': True,
        'university': uni.name,
        'study_level': target_degree or 'all',
        'page': page_obj.number,
        'page_size': page_size,
        'total_pages': paginator.num_pages,
        'total_count': paginator.count,
        'total_available_count': total_available,
        'verified_matches_count': verified_cnt,
        'potential_matches_count': potential_cnt,
        'profile_incomplete_count': incomplete_cnt,
        'requirements_not_met_count': not_met_cnt,
        'insufficient_info_count': insufficient_cnt,
        'matched_courses_count': matched_count,
        'verification_courses_count': verification_count,
        'has_next': page_obj.has_next(),
        'has_prev': page_obj.has_previous(),
        'courses': course_rows,
    })


@require_GET
@never_cache
def course_detail_api(request, course_id):
    """Return full course details, official sources, and profile eligibility assessment."""
    student_profile = _get_session_profile(request)
    course = get_object_or_404(
        Course.objects.select_related('university__country', 'canonical_course').prefetch_related(
            Prefetch(
                'academic_requirements',
                queryset=AcademicRequirement.objects.all(),
                to_attr='prefetched_academic_requirements',
            ),
            Prefetch(
                'university__english_requirements',
                queryset=EnglishRequirement.objects.filter(verification_status='VERIFIED'),
                to_attr='prefetched_english_requirements',
            ),
            Prefetch(
                'university__admission_policies',
                queryset=UniversityAdmissionPolicy.objects.filter(is_active=True, verification_status='VERIFIED'),
                to_attr='prefetched_admission_policies',
            ),
        ),
        pk=course_id,
        is_approved=True,
    )
    if course.is_duplicate_merged and course.canonical_course_id:
        course = course.canonical_course
    elif not course.is_active:
        from django.http import Http404
        raise Http404('Course is not active.')
    scholarships = list(course.university.scholarships.filter(is_active=True))
    course_schols = [s for s in scholarships if s.course_id in (None, course.pk)]
    ev = (
        UniversityMatchingService.match_course(student_profile, course, scholarships=course_schols)
        if student_profile is not None
        else None
    )
    return _json_personalized_response({
        'ok': True,
        'university': course.university.name,
        'university_slug': course.university.slug,
        'course': _serialize_course(course, university_scholarships=scholarships, eligibility=ev),
        'admission_disclaimer': ADMISSION_DISCLAIMER,
    })


@staff_member_required
@require_GET
@never_cache
def api_admin_discovery_coverage(request):
    """Staff-only discovery coverage breakdown across all target countries."""
    rows = []
    for cov in CountryDiscoveryCoverage.objects.select_related('country').order_by('country__display_order'):
        rows.append({
            'country': cov.country.name,
            'authoritative_total': cov.authoritative_institution_count,
            'discovered': cov.discovered_university_count,
            'verified': cov.verified_universities_count,
            'verified_domains': cov.verified_domain_count,
            'undergrad_catalogues': cov.undergrad_catalogues_count,
            'postgrad_catalogues': cov.postgrad_catalogues_count,
            'bachelors_universities': cov.bachelors_universities_count,
            'masters_universities': cov.masters_universities_count,
            'both_levels_universities': cov.both_levels_universities_count,
            'with_courses': cov.universities_with_courses_count,
            'verified_logos': cov.verified_logos_count,
            'qs_matched': cov.qs_matched_count,
            'bachelors_courses': cov.bachelors_courses_count,
            'masters_courses': cov.masters_courses_count,
            'courses_total': cov.courses_total_count,
            'courses_with_tuition': cov.courses_with_tuition_count,
            'courses_with_ielts': cov.courses_with_ielts_count,
            'courses_with_pte': cov.courses_with_pte_count,
            'courses_with_moi': cov.courses_with_moi_count,
            'courses_with_requirements': cov.courses_with_requirements_count,
            'courses_with_scholarships': cov.courses_with_scholarships_count,
            'courses_with_intake': cov.courses_with_intake_count,
            'courses_with_sources': cov.courses_with_sources_count,
            'pending_verification': cov.pending_verification_count,
            'failed': cov.failed_collection_count,
            'coverage_percent': cov.coverage_percent,
            'last_reconciled_at': cov.last_reconciled_at.isoformat() if cov.last_reconciled_at else '',
        })
    total_active = Course.objects.filter(is_active=True, is_approved=True).count()
    with_rules = AcademicRequirement.objects.values('course_id').distinct().count()
    with_tuition = Course.objects.filter(is_active=True, is_approved=True, tuition_fee__isnull=False).count()
    with_eng = Course.objects.filter(is_active=True, is_approved=True).filter(
        Q(min_ielts_overall__isnull=False) | Q(min_pte_overall__isnull=False)
    ).count()
    quality_pct = round(((with_tuition + with_eng + with_rules) / max(1, total_active * 3)) * 100.0, 1) if total_active else 0.0
    last_ok_run = SourceSyncRun.objects.filter(status__in=(SourceSyncRun.STATUS_SUCCESS, SourceSyncRun.STATUS_PARTIAL)).order_by('-started_at').first()
    return JsonResponse({
        'ok': True,
        'total_universities': University.objects.filter(is_active=True).count(),
        'bachelors_courses': Course.objects.filter(is_active=True, is_approved=True, degree_level=Course.DEGREE_BACHELORS).count(),
        'masters_courses': Course.objects.filter(is_active=True, is_approved=True, degree_level=Course.DEGREE_MASTERS).count(),
        'subject_taxonomy_count': SubjectTaxonomy.objects.filter(is_active=True).count(),
        'courses_with_academic_rules_count': with_rules,
        'provenance_records_count': FieldProvenance.objects.count(),
        'pending_queue_tasks': CrawlQueueTask.objects.filter(status=CrawlQueueTask.STATUS_PENDING).count(),
        'failed_crawl_jobs': CrawlQueueTask.objects.filter(status=CrawlQueueTask.STATUS_FAILED).count(),
        'completed_queue_tasks': CrawlQueueTask.objects.filter(status=CrawlQueueTask.STATUS_COMPLETED).count(),
        'last_successful_crawl': last_ok_run.started_at.isoformat() if last_ok_run else '',
        'data_quality_percent': quality_pct,
        'countries': rows,
    })


@staff_member_required
@require_GET
@never_cache
def api_admin_sync_status(request):
    settings_obj = SyncSettings.get_solo()
    last_run = SourceSyncRun.objects.order_by('-started_at').first()
    return JsonResponse({
        'ok': True,
        'daily_sync_enabled': settings_obj.daily_sync_enabled,
        'default_max_pages_per_run': settings_obj.default_max_pages_per_run,
        'last_run': {
            'university': last_run.university.name,
            'status': last_run.status,
            'started_at': last_run.started_at.isoformat(),
            'report_notes': last_run.report_notes,
        } if last_run else None,
        'failed_checks_count': SourceCheckLog.objects.filter(
            outcome__in=(SourceCheckLog.OUTCOME_FAILED, SourceCheckLog.OUTCOME_BLOCKED)
        ).count(),
    })


@staff_member_required
@require_GET
@never_cache
def api_admin_sync_history(request):
    runs = [
        {
            'id': r.pk,
            'university': r.university.name,
            'trigger_type': r.trigger_type,
            'status': r.status,
            'discovered_count': r.discovered_count,
            'started_at': r.started_at.isoformat(),
            'report_notes': r.report_notes,
        }
        for r in SourceSyncRun.objects.select_related('university').order_by('-started_at')[:30]
    ]
    jobs = [
        {
            'id': j.pk,
            'university': j.university.name,
            'change_detected': j.change_detected,
            'changed_fields': j.changed_fields,
            'status': j.processing_status,
            'started_at': j.started_at.isoformat(),
        }
        for j in SynchronizationJob.objects.select_related('university').order_by('-started_at')[:30]
    ]
    return JsonResponse({'ok': True, 'sync_runs': runs, 'sync_jobs': jobs})


@staff_member_required
@require_POST
@never_cache
def api_admin_discovery_run(request):
    country_slug = (request.POST.get('country') or '').strip()
    svc = UniversityDiscoveryService()
    countries = Country.objects.filter(is_active=True)
    if country_slug:
        countries = countries.filter(Q(slug__iexact=country_slug) | Q(name__iexact=country_slug))
    jobs = [svc.discover_country(c).status for c in countries]
    return JsonResponse({'ok': True, 'jobs_run': len(jobs), 'statuses': jobs})


@staff_member_required
@require_POST
@never_cache
def api_admin_sync_run(request):
    target = (request.POST.get('target') or '').strip()
    if target == 'qs':
        return JsonResponse({'ok': True, 'qs_sync': sync_qs_rankings()})
    uni_slug = (request.POST.get('university') or '').strip()
    if uni_slug:
        uni = get_object_or_404(University, slug=uni_slug, is_active=True)
        run = run_university_discovery_sync(uni, auto_publish=True, started_by=request.user)
        return JsonResponse({'ok': True, 'status': run.status, 'report_notes': run.report_notes})
    return JsonResponse({'ok': True, 'message': 'Specify university=<slug> or target=qs.'})


@staff_member_required
@require_POST
@never_cache
def api_admin_university_resync(request, slug):
    uni = get_object_or_404(University, slug=slug, is_active=True)
    result = UniversityDataCollector.collect_for_university(uni, max_pages=15, auto_publish=True)
    run = result.get('course_sync_run')
    return JsonResponse({
        'ok': True,
        'domain_verification': result.get('domain_verification'),
        'sync_status': run.status if run else 'skipped',
        'report_notes': run.report_notes if run else '',
    })
