from django.db.models import Prefetch
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .forms import StudentProfileForm
from .models import Country, Course, StudentProfile, University

SESSION_PROFILE_KEY = 'student_profile_id'
ALLOWED_SCREENS = {'home', 'form', 'countries'}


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
        'ielts_overall': f'{profile.ielts_overall:.1f}',
        'study_level': profile.study_level,
    }


def _serialize_course(course):
    """Serialize a Course record with empty strings for unverified/unavailable fields."""
    return {
        'id': course.pk,
        'name': course.name,
        'degree_level': course.degree_level,
        'degree_label': course.get_degree_level_display(),
        'tuition_fee': f'{course.tuition_fee:,.2f}' if course.tuition_fee is not None else '',
        'currency': course.currency,
        'tuition_academic_year': course.tuition_academic_year,
        'tuition_fee_period': course.tuition_fee_period,
        'duration': course.duration,
        'campus': course.campus,
        'intake': course.intake,
        'min_ielts_overall': f'{course.min_ielts_overall:.1f}' if course.min_ielts_overall is not None else '',
        'min_ielts_listening': (
            f'{course.min_ielts_listening:.1f}' if course.min_ielts_listening is not None else ''
        ),
        'min_ielts_reading': f'{course.min_ielts_reading:.1f}' if course.min_ielts_reading is not None else '',
        'min_ielts_writing': f'{course.min_ielts_writing:.1f}' if course.min_ielts_writing is not None else '',
        'min_ielts_speaking': (
            f'{course.min_ielts_speaking:.1f}' if course.min_ielts_speaking is not None else ''
        ),
        'min_gpa_cgpa': f'{course.min_gpa_cgpa:.2f}' if course.min_gpa_cgpa is not None else '',
        'grading_scale': course.grading_scale,
        'academic_background_requirements': course.academic_background_requirements,
        'scholarship_details': course.scholarship_details,
        'official_source_url': course.official_source_url,
        'verification_date': course.verification_date.isoformat() if course.verification_date else '',
        'is_demo': course.is_demo,
    }


def _build_catalog_payload():
    """Fetch active Countries, Universities, and Courses from SQLite (no student PII)."""
    countries_qs = Country.objects.filter(is_active=True)
    active_courses_prefetch = Prefetch(
        'courses',
        queryset=Course.objects.filter(is_active=True, is_approved=True).order_by('degree_level', 'name'),
        to_attr='active_courses',
    )
    universities_qs = (
        University.objects.filter(is_active=True, country__is_active=True)
        .select_related('country')
        .prefetch_related(active_courses_prefetch)
        .order_by('name')
    )

    countries_data = [
        {
            'id': c.name,
            'slug': c.slug,
            'label': c.short_label,
            'flag': c.flag_emoji,
        }
        for c in countries_qs
    ]

    universities_data = [
        {
            'id': u.slug,
            'name': u.name,
            'country': u.country.name,
            'country_label': u.country.short_label,
            'location': u.campus_location,
            'official_website': u.official_website,
            'qs_ranking': u.qs_ranking,
            'qs_ranking_year': u.qs_ranking_year,
            'last_verified_date': u.last_verified_date.isoformat() if u.last_verified_date else '',
            'is_demo': u.is_demo,
            'courses': [_serialize_course(course) for course in u.active_courses],
        }
        for u in universities_qs
    ]

    return {
        'countries': countries_data,
        'universities': universities_data,
    }


@never_cache
def home(request):
    """Render the StudyPath BD interface with the session profile and DB catalog."""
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
            'catalog_data': _build_catalog_payload(),
        },
    )


@require_GET
@never_cache
def catalog_api(request):
    """Return active countries, universities, and courses from SQLite as JSON."""
    return JsonResponse(_build_catalog_payload())


@require_GET
@never_cache
def current_profile(request):
    """Return only the current visitor session's saved profile as JSON."""
    student_profile = _get_session_profile(request)
    if student_profile is None:
        return JsonResponse({'has_profile': False})
    return JsonResponse(_serialize_profile(student_profile))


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
        if is_ajax:
            return JsonResponse({
                'ok': True,
                'profile': _serialize_profile(saved_profile),
                'redirect_screen': 'countries',
            })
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
            'catalog_data': _build_catalog_payload(),
        },
        status=400,
    )
