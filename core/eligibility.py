import re
from decimal import Decimal

from django.db import transaction

from .models import Course, EligibilityResult
from .services.course_deduplication import deduplicate_courses_in_memory
from .services.policy_engine import SCOPE_PRECEDENCE, resolve_effective_course_policies
from .services.subject_matcher import (
    MATCH_CATEGORY_LABELS,
    MATCH_NEEDS_VERIFICATION,
    MATCH_NOT_ELIGIBLE,
    MATCH_POTENTIAL_ADDITIONAL,
    MATCH_RELATED,
    MATCH_STRONG,
    MATCH_SUBJECT_NOT_PROVIDED,
    evaluate_subject_match,
)

STATUS_ELIGIBLE = EligibilityResult.STATUS_ELIGIBLE
STATUS_POTENTIALLY_ELIGIBLE = EligibilityResult.STATUS_POTENTIALLY_ELIGIBLE
STATUS_PROFILE_INCOMPLETE = EligibilityResult.STATUS_PROFILE_INCOMPLETE
STATUS_IMPROVEMENT_REQUIRED = EligibilityResult.STATUS_IMPROVEMENT_REQUIRED
STATUS_NOT_ELIGIBLE = EligibilityResult.STATUS_NOT_ELIGIBLE
STATUS_INSUFFICIENT_INFO = EligibilityResult.STATUS_INSUFFICIENT_INFO

STATE_PASS = 'PASS'
STATE_FAIL = 'FAIL'
STATE_UNKNOWN = 'UNKNOWN'

INTERNAL_MEETS = 'MEETS_VERIFIED_CRITERIA'
INTERNAL_POTENTIAL = 'POTENTIAL_MATCH'
INTERNAL_PROFILE_INCOMPLETE = 'PROFILE_INCOMPLETE'
INTERNAL_IMPROVEMENT_REQUIRED = 'IMPROVEMENT_REQUIRED'
INTERNAL_VERIFY = 'UNIVERSITY_DATA_INCOMPLETE'
INTERNAL_INSUFFICIENT = 'UNIVERSITY_DATA_INCOMPLETE'
INTERNAL_DOES_NOT_MEET = 'REQUIREMENTS_NOT_MET'
INTERNAL_SUBJECT_NOT_MET = 'SUBJECT_REQUIREMENT_NOT_MET'
INTERNAL_ACADEMIC_NOT_MET = 'ACADEMIC_REQUIREMENT_NOT_MET'
INTERNAL_LANGUAGE_NOT_MET = 'LANGUAGE_REQUIREMENT_NOT_MET'
INTERNAL_DEGREE_NOT_ELIGIBLE = 'DEGREE_LEVEL_NOT_ELIGIBLE'

STATUS_LABELS = {
    STATUS_ELIGIBLE: 'Verified Match',
    STATUS_POTENTIALLY_ELIGIBLE: 'Potential Match',
    STATUS_PROFILE_INCOMPLETE: 'More Information Required',
    STATUS_IMPROVEMENT_REQUIRED: 'Improvement Required',
    STATUS_NOT_ELIGIBLE: 'Not Eligible',
    STATUS_INSUFFICIENT_INFO: 'More Information Required',
}

NO_ENGLISH_NOTICE = (
    'Recommendations are based on your academic profile. '
    'English language proficiency requirements need to be confirmed.'
)

ADMISSION_DISCLAIMER = 'Final admission decisions are made by the respective university.'

STATUS_PRIORITY = {
    STATUS_ELIGIBLE: 0,
    STATUS_POTENTIALLY_ELIGIBLE: 1,
    STATUS_PROFILE_INCOMPLETE: 2,
    STATUS_INSUFFICIENT_INFO: 3,
    STATUS_IMPROVEMENT_REQUIRED: 4,
    STATUS_NOT_ELIGIBLE: 5,
}


def _has_bachelor_background(profile):
    return (
        profile is not None
        and profile.bachelor_cgpa is not None
        and profile.bachelor_passing_year is not None
    )


def _has_ielts_band_requirements(course):
    return any(
        val is not None
        for val in (
            course.min_ielts_listening,
            course.min_ielts_reading,
            course.min_ielts_writing,
            course.min_ielts_speaking,
        )
    )


def _effective_academic_thresholds(course, resolved_policies=None):
    """
    Resolve explicit SSC/HSC/Bachelor GPA thresholds safely from course overrides and
    verified inherited Bangladesh/degree policies. Never treats Foundation, Diploma, STPM,
    percentage, or unspecified grading_scale values as Bangladeshi HSC (5.00) or Bachelor (4.00) GPA
    without explicit official equivalency.
    """
    resolved = resolved_policies or {}
    min_ssc = resolved.get('min_ssc_gpa') if resolved.get('min_ssc_gpa') is not None else course.min_ssc_gpa
    min_hsc = resolved.get('min_hsc_gpa') if resolved.get('min_hsc_gpa') is not None else course.min_hsc_gpa
    min_bachelor = (
        resolved.get('min_bachelor_cgpa')
        if resolved.get('min_bachelor_cgpa') is not None
        else course.min_bachelor_cgpa
    )
    unknown_equivalency_msg = ''

    # Also consult course-specific verified Bangladesh AcademicRequirement rows if course GPAs are unset
    acad_reqs = getattr(course, 'prefetched_academic_requirements', None)
    if acad_reqs:
        for req in acad_reqs:
            if (req.applicant_country or '').lower() == 'bangladesh' and req.minimum_gpa is not None and req.maximum_gpa_scale is not None:
                if req.maximum_gpa_scale == Decimal('5.00') and course.degree_level == Course.DEGREE_BACHELORS and min_hsc is None:
                    min_hsc = req.minimum_gpa
                elif req.maximum_gpa_scale == Decimal('4.00') and course.degree_level in (Course.DEGREE_MASTERS, Course.DEGREE_DOCTORAL) and min_bachelor is None:
                    min_bachelor = req.minimum_gpa

    if course.min_gpa_cgpa is not None:
        scale = (course.grading_scale or '').strip().lower()
        val = course.min_gpa_cgpa
        non_bd_markers = (
            '100', 'percent', '%', 'atar', 'foundation', 'diploma', 'stpm', 'matric',
            'ib', 'a-level', 'a level', 'o-level', 'o level', 'uec', '7.0', '7',
            'uk', 'first', '2:1', '2:2', '9.0', '4.3', '4.5', '12',
        )
        is_foreign_non_equiv = (not scale) or any(marker in scale for marker in non_bd_markers)
        if is_foreign_non_equiv:
            if min_hsc is None and min_bachelor is None and min_ssc is None:
                unknown_equivalency_msg = (
                    f"Course lists minimum grade {val:.2f} ({course.grading_scale or 'unspecified scale'}); "
                    'verified Bangladeshi qualification equivalency is unknown and cannot be assumed as passed.'
                )
        else:
            if ('5.0' in scale or '5' in scale or 'hsc' in scale) and course.degree_level == Course.DEGREE_BACHELORS and val <= Decimal('5.00'):
                if min_hsc is None:
                    min_hsc = val
            elif ('4.0' in scale or '4' in scale or 'bachelor' in scale) and course.degree_level in (Course.DEGREE_MASTERS, Course.DEGREE_DOCTORAL) and val <= Decimal('4.00'):
                if min_bachelor is None:
                    min_bachelor = val
            elif min_hsc is None and min_bachelor is None and min_ssc is None:
                unknown_equivalency_msg = (
                    f"Course lists minimum grade {val:.2f} ({course.grading_scale}); "
                    'verified Bangladeshi qualification equivalency requires manual confirmation.'
                )

    return min_ssc, min_hsc, min_bachelor, unknown_equivalency_msg


def _evaluate_academic(profile, course, resolved_policies=None):
    """Evaluate SSC, HSC, and Bachelor's academic criteria using PASS / FAIL / UNKNOWN."""
    if profile is None:
        return (
            STATUS_INSUFFICIENT_INFO,
            STATE_UNKNOWN,
            ['Create your academic profile to compare academic requirements.'],
            [],
            False,
            True,
        )

    resolved = resolved_policies or {}
    min_ssc, min_hsc, min_bachelor, unknown_equiv_msg = _effective_academic_thresholds(course, resolved_policies=resolved)
    acad_scope = resolved.get('academic_policy_source_scope') or 'course'
    acad_prov = next((p for p in resolved.get('provenance_items', []) if p.get('criterion', '').startswith(('Bangladesh', 'SSC', 'Stricter'))), {})
    scope_disp = {'degree_level': 'degree-level', 'university': 'university-wide', 'faculty': 'faculty-level', 'department': 'department-level', 'campus': 'campus-level'}.get(acad_scope, acad_scope)
    acad_tag = f' ({scope_disp} Bangladesh policy)' if acad_scope and acad_scope != 'course' else ''
    has_bachelor = _has_bachelor_background(profile)
    reasons = []
    comparisons = []
    failed = False
    verified_academic_checked = False
    has_unknown = bool(unknown_equiv_msg)

    if course.degree_level in (Course.DEGREE_MASTERS, Course.DEGREE_DOCTORAL) and not has_bachelor:
        failed = True
        msg_bach = f"{course.get_degree_level_display()} programs require a Bachelor's degree qualification."
        reasons.append(msg_bach)
        comparisons.append({
            'label': "Bachelor's Qualification",
            'required': 'Completed / Pursuing with CGPA & Year',
            'student': 'Not provided',
            'gap': 'Missing Bachelor qualification',
            'status_color': 'red',
            'status_text': 'Not Satisfied',
            'required_improvement': "Requires completed/pursuing Bachelor's CGPA & Year",
            'official_source': acad_prov.get('official_source_url') or course.entry_requirements_source_url or course.official_source_url or '',
            'reason': msg_bach,
            'met': False,
        })

    if min_ssc is not None:
        verified_academic_checked = True
        stu_ssc = Decimal(str(profile.ssc_gpa))
        req_ssc = Decimal(str(min_ssc))
        met = stu_ssc >= req_ssc
        gap_val = (req_ssc - stu_ssc).quantize(Decimal('0.01'))
        msg_ssc = (
            f'SSC GPA {stu_ssc:.2f} meets the minimum {req_ssc:.2f}{acad_tag}.'
            if met
            else f'Required SSC GPA: {req_ssc:.2f}{acad_tag} · Your SSC GPA: {stu_ssc:.2f} · Improvement Required: {gap_val:.2f}.'
        )
        comparisons.append({
            'label': f'SSC GPA (out of 5.00){acad_tag}',
            'required': f'{req_ssc:.2f}',
            'student': f'{stu_ssc:.2f}',
            'gap': 'Met' if met else f'-{gap_val:.2f} GPA',
            'source_url': acad_prov.get('official_source_url') or course.entry_requirements_source_url or course.official_source_url,
            'verification_date': acad_prov.get('verification_date') or (course.verification_date.isoformat() if course.verification_date else ''),
            'policy_scope': acad_scope,
            'status_color': 'green' if met else 'amber',
            'status_text': 'Satisfied' if met else 'Improvement Required',
            'required_improvement': 'None' if met else f'+{gap_val:.2f} SSC GPA',
            'official_source': acad_prov.get('official_source_url') or course.entry_requirements_source_url or course.official_source_url or '',
            'reason': msg_ssc,
            'met': met,
        })
        if not met:
            failed = True
            reasons.append(msg_ssc)
        else:
            reasons.append(msg_ssc)

    if min_hsc is not None:
        verified_academic_checked = True
        stu_hsc = Decimal(str(profile.hsc_gpa))
        req_hsc = Decimal(str(min_hsc))
        met = stu_hsc >= req_hsc
        gap_val = (req_hsc - stu_hsc).quantize(Decimal('0.01'))
        msg_hsc = (
            f'HSC GPA {stu_hsc:.2f} meets the minimum {req_hsc:.2f}{acad_tag}.'
            if met
            else f'Required HSC GPA: {req_hsc:.2f}{acad_tag} · Your HSC GPA: {stu_hsc:.2f} · Improvement Required: {gap_val:.2f}.'
        )
        comparisons.append({
            'label': f'HSC GPA (out of 5.00){acad_tag}',
            'required': f'{req_hsc:.2f}',
            'student': f'{stu_hsc:.2f}',
            'gap': 'Met' if met else f'-{gap_val:.2f} GPA',
            'source_url': acad_prov.get('official_source_url') or course.entry_requirements_source_url or course.official_source_url,
            'verification_date': acad_prov.get('verification_date') or (course.verification_date.isoformat() if course.verification_date else ''),
            'policy_scope': acad_scope,
            'status_color': 'green' if met else 'amber',
            'status_text': 'Satisfied' if met else 'Improvement Required',
            'required_improvement': 'None' if met else f'+{gap_val:.2f} HSC GPA',
            'official_source': acad_prov.get('official_source_url') or course.entry_requirements_source_url or course.official_source_url or '',
            'reason': msg_hsc,
            'met': met,
        })
        if not met:
            failed = True
            reasons.append(msg_hsc)
        else:
            reasons.append(msg_hsc)

    if min_bachelor is not None:
        verified_academic_checked = True
        if has_bachelor:
            stu_bach = Decimal(str(profile.bachelor_cgpa))
            req_bach = Decimal(str(min_bachelor))
            met = stu_bach >= req_bach
            gap_val = (req_bach - stu_bach).quantize(Decimal('0.01'))
            msg_bach_cgpa = (
                f"Bachelor's CGPA {stu_bach:.2f} meets the minimum {req_bach:.2f}{acad_tag}."
                if met
                else f"Required Bachelor's CGPA: {req_bach:.2f}{acad_tag} · Your CGPA: {stu_bach:.2f} · Improvement Required: {gap_val:.2f}."
            )
            comparisons.append({
                'label': f"Bachelor's CGPA (out of 4.00){acad_tag}",
                'required': f'{req_bach:.2f}',
                'student': f'{stu_bach:.2f}',
                'gap': 'Met' if met else f'-{gap_val:.2f} CGPA',
                'source_url': acad_prov.get('official_source_url') or course.entry_requirements_source_url or course.official_source_url,
                'verification_date': acad_prov.get('verification_date') or (course.verification_date.isoformat() if course.verification_date else ''),
                'policy_scope': acad_scope,
                'status_color': 'green' if met else 'amber',
                'status_text': 'Satisfied' if met else 'Improvement Required',
                'required_improvement': 'None' if met else f"+{gap_val:.2f} Bachelor's CGPA",
                'official_source': acad_prov.get('official_source_url') or course.entry_requirements_source_url or course.official_source_url or '',
                'reason': msg_bach_cgpa,
                'met': met,
            })
            if not met:
                failed = True
                reasons.append(msg_bach_cgpa)
            else:
                reasons.append(msg_bach_cgpa)
        elif course.degree_level not in (Course.DEGREE_MASTERS, Course.DEGREE_DOCTORAL):
            failed = True
            reasons.append(f"Minimum Bachelor's CGPA {min_bachelor:.2f} is required.")

    if resolved.get('bd_three_year_bachelor_policy') not in ('', 'unspecified', None):
        b3_map = {
            'accepted': '3-year Bachelor accepted for entry.',
            'accepted_with_masters': "Bangladesh 3-year Bachelor requires a completed Master's; 4-year Honours qualifies directly.",
            'pathway_required': "Bangladesh 3-year Bachelor requires a Pre-Master's / qualifying pathway; 4-year Honours qualifies directly.",
            'not_accepted': "Only 4-year Bangladesh Bachelor (Honours) is accepted for direct Master's entry.",
        }
        msg_3yr = b3_map.get(resolved['bd_three_year_bachelor_policy'])
        if msg_3yr:
            reasons.append(msg_3yr)

    if unknown_equiv_msg:
        reasons.append(unknown_equiv_msg)

    if failed:
        if resolved.get('pathway_option'):
            reasons.append(f"Alternative Pathway: {resolved['pathway_option']}")
        return STATUS_NOT_ELIGIBLE, STATE_FAIL, reasons, comparisons, verified_academic_checked, False

    if unknown_equiv_msg or not verified_academic_checked:
        if not verified_academic_checked and not unknown_equiv_msg:
            reasons.append(
                f'Academic thresholds are not yet published for this program '
                f'(your profile: HSC GPA {profile.hsc_gpa:.2f}'
                f"{f', Bachelor CGPA {profile.bachelor_cgpa:.2f}' if has_bachelor else ''})."
            )
        return STATUS_INSUFFICIENT_INFO, STATE_UNKNOWN, reasons, comparisons, verified_academic_checked, True

    return STATUS_ELIGIBLE, STATE_PASS, reasons, comparisons, True, False


def _resolve_english_requirements(course, resolved_policies=None):
    """
    Resolve program-specific English thresholds first, then inherited faculty/degree/university
    UniversityAdmissionPolicy rows, then legacy EnglishRequirement fallback.
    Never converts between IELTS and PTE.
    """
    resolved = resolved_policies or {}
    req_ielts = resolved.get('min_ielts_overall') if resolved.get('min_ielts_overall') is not None else course.min_ielts_overall
    bands = {
        'listening': resolved.get('min_ielts_listening') if resolved.get('min_ielts_listening') is not None else course.min_ielts_listening,
        'reading': resolved.get('min_ielts_reading') if resolved.get('min_ielts_reading') is not None else course.min_ielts_reading,
        'writing': resolved.get('min_ielts_writing') if resolved.get('min_ielts_writing') is not None else course.min_ielts_writing,
        'speaking': resolved.get('min_ielts_speaking') if resolved.get('min_ielts_speaking') is not None else course.min_ielts_speaking,
    }
    req_pte = resolved.get('min_pte_overall') if resolved.get('min_pte_overall') is not None else course.min_pte_overall
    pte_notes = resolved.get('min_pte_band_notes') or course.min_pte_band_notes or ''
    policy_source = resolved.get('english_policy_source_scope') or ('course' if (course.min_ielts_overall or course.min_pte_overall) else 'course')

    if req_ielts is None or req_pte is None:
        uni_eng_rows = getattr(getattr(course, 'university', None), 'prefetched_english_requirements', None)
        if uni_eng_rows is None and getattr(course, 'university_id', None):
            uni_eng_rows = list(course.university.english_requirements.filter(verification_status='VERIFIED'))
        uni_eng_rows = uni_eng_rows or []

        course_rows = [r for r in uni_eng_rows if r.course_id == course.pk]
        uni_rows = [
            r for r in uni_eng_rows
            if r.course_id is None
            and (
                not getattr(r, 'requirement_scope', '')
                or str(getattr(r, 'requirement_scope', '')).lower()
                in ('all', 'both', 'university', str(course.degree_level).lower())
            )
        ]
        for row in course_rows + uni_rows:
            scope = 'course' if row.course_id == course.pk else 'university'
            if scope == 'university' and not (course.english_requirements_source_url or getattr(course.university, 'english_page_url', '') or getattr(row, 'official_source_url', '')):
                continue
            t_type = (row.test_type or '').upper()
            if 'IELTS' in t_type and req_ielts is None and row.minimum_overall_score is not None:
                req_ielts = row.minimum_overall_score
                if not any(v is not None for v in bands.values()):
                    bands = {
                        'listening': row.listening_requirement,
                        'reading': row.reading_requirement,
                        'writing': row.writing_requirement,
                        'speaking': row.speaking_requirement,
                    }
                if scope == 'university':
                    policy_source = 'university'
            elif 'PTE' in t_type and req_pte is None and row.minimum_overall_score is not None:
                req_pte = int(row.minimum_overall_score)
                if not pte_notes and row.other_requirements:
                    pte_notes = row.other_requirements
                if scope == 'university':
                    policy_source = 'university'

    return req_ielts, bands, req_pte, pte_notes, policy_source


def _evaluate_english(profile, course, student_english_bands=None, resolved_policies=None):
    """
    Evaluate English language proficiency across Scenarios A, B, C, and D with
    explicit PASS / FAIL / UNKNOWN states and policy-inheritance support.
    """
    req_ielts, req_bands, req_pte, pte_notes, policy_source = _resolve_english_requirements(
        course, resolved_policies=resolved_policies
    )
    policy_tag = f' ({policy_source} official policy)' if policy_source and policy_source != 'course' else ''

    if profile is None:
        return STATUS_PROFILE_INCOMPLETE, STATE_UNKNOWN, [NO_ENGLISH_NOTICE], [], False, True

    has_ielts = profile.ielts_overall is not None
    has_pte = profile.pte_overall is not None
    has_any_english_req = req_ielts is not None or req_pte is not None

    if not has_ielts and not has_pte:
        if not has_any_english_req:
            return STATUS_INSUFFICIENT_INFO, STATE_UNKNOWN, [NO_ENGLISH_NOTICE], [], False, False
        return (
            STATUS_PROFILE_INCOMPLETE,
            STATE_UNKNOWN,
            [NO_ENGLISH_NOTICE],
            [],
            True,
            True,
        )

    reasons = []
    comparisons = []
    confirmed_pass = False
    band_pending_pass = False
    failed_checks = []
    failed_band = False
    unverified_course_checks = []
    band_mins_exist = any(v is not None for v in req_bands.values())

    resolved_eng_src = (
        getattr(course, 'english_requirements_source_url', '')
        or getattr(getattr(course, 'university', None), 'english_page_url', '')
        or course.official_source_url
        or ''
    )
    if resolved_policies:
        eng_prov = next((p for p in resolved_policies.get('provenance_items', []) if 'IELTS' in p.get('criterion', '') or 'PTE' in p.get('criterion', '')), {})
        if eng_prov.get('official_source_url'):
            resolved_eng_src = eng_prov['official_source_url']

    if has_ielts:
        if req_ielts is not None:
            stu_ielts = Decimal(str(profile.ielts_overall))
            req_ielts_dec = Decimal(str(req_ielts))
            met = stu_ielts >= req_ielts_dec
            gap_ielts = (req_ielts_dec - stu_ielts).quantize(Decimal('0.1'))
            ielts_reason = (
                f'Your IELTS score {stu_ielts:.1f} meets the minimum requirement ({req_ielts_dec:.1f}){policy_tag}.'
                if met
                else f'Required IELTS: {req_ielts_dec:.1f}{policy_tag} · Your IELTS: {stu_ielts:.1f} · Improvement Required: {gap_ielts:.1f}.'
            )
            comparisons.append({
                'label': f'IELTS Overall{policy_tag}',
                'required': f'{req_ielts_dec:.1f}',
                'student': f'{stu_ielts:.1f}',
                'gap': 'Met' if met else f'-{gap_ielts:.1f} IELTS',
                'policy_scope': policy_source,
                'status_color': 'green' if met else 'amber',
                'status_text': 'Satisfied' if met else 'Improvement Required',
                'required_improvement': 'None' if met else f'+{gap_ielts:.1f} IELTS overall',
                'official_source': resolved_eng_src,
                'reason': ielts_reason,
                'met': met,
            })
            if met:
                if band_mins_exist:
                    if isinstance(student_english_bands, dict):
                        band_failed_msgs = []
                        for b_name, min_b in req_bands.items():
                            if min_b is None:
                                continue
                            stu_b = student_english_bands.get(b_name)
                            if stu_b is None:
                                band_pending_pass = True
                            elif Decimal(str(stu_b)) < min_b:
                                stu_b_dec = Decimal(str(stu_b)).quantize(Decimal('0.1'))
                                gap_b = (min_b - stu_b_dec).quantize(Decimal('0.1'))
                                band_failed_msgs.append(
                                    f'Required IELTS {b_name.capitalize()}: {min_b:.1f} · Your {b_name.capitalize()}: {stu_b_dec:.1f} · Improvement Required: {gap_b:.1f}.'
                                )
                        if band_failed_msgs:
                            failed_band = True
                            failed_checks.extend(band_failed_msgs)
                            comparisons.append({
                                'label': 'IELTS Band Minimums',
                                'required': ', '.join(f'{k[0].upper()} {v:.1f}' for k, v in req_bands.items() if v is not None),
                                'student': ', '.join(f'{k[0].upper()} {Decimal(str(student_english_bands.get(k))):.1f}' for k in req_bands if student_english_bands.get(k) is not None) or 'Band score below minimum',
                                'gap': 'Band below min',
                                'status_color': 'red',
                                'status_text': 'Not Satisfied',
                                'required_improvement': '; '.join(band_failed_msgs),
                                'official_source': resolved_eng_src,
                                'reason': band_failed_msgs[0],
                                'met': False,
                            })
                        elif not band_pending_pass:
                            confirmed_pass = True
                            reasons.append(
                                f'Your IELTS score {profile.ielts_overall:.1f} and component bands meet published requirements{policy_tag}.'
                            )
                    else:
                        band_pending_pass = True
                        bands_txt = ', '.join(f'{k.capitalize()} {v:.1f}' for k, v in req_bands.items() if v is not None)
                        msg_missing_bands = (
                            f'Your IELTS overall score {profile.ielts_overall:.1f} meets {req_ielts:.1f}{policy_tag}, '
                            f'but minimum bands ({bands_txt}) apply and individual band scores are missing in your profile.'
                        )
                        reasons.append(msg_missing_bands)
                        comparisons.append({
                            'label': f'IELTS Band Minimums{policy_tag}',
                            'required': bands_txt,
                            'student': 'Individual bands not entered',
                            'gap': 'Missing student bands',
                            'status_color': 'grey',
                            'status_text': 'More Info Required',
                            'required_improvement': 'Add your individual IELTS band scores to verify',
                            'official_source': resolved_eng_src,
                            'reason': msg_missing_bands,
                            'met': False,
                        })
                else:
                    confirmed_pass = True
                    reasons.append(
                        f'Your IELTS score {profile.ielts_overall:.1f} meets the minimum requirement ({req_ielts:.1f}){policy_tag}.'
                    )
            else:
                gap = (req_ielts - profile.ielts_overall).quantize(Decimal('0.1'))
                failed_checks.append(
                    f'Required IELTS: {req_ielts:.1f}{policy_tag} · Your IELTS: {profile.ielts_overall:.1f} · Improvement Required: {gap:.1f}.'
                )
        else:
            unverified_course_checks.append(
                f'Your IELTS score ({profile.ielts_overall:.1f}) was provided, but no verified IELTS requirement is published for this course.'
            )

    if has_pte:
        if req_pte is not None:
            met = profile.pte_overall >= req_pte
            gap_pte_cmp = int(req_pte) - int(profile.pte_overall)
            pte_reason = (
                f'Your PTE Academic score {profile.pte_overall} meets the minimum requirement ({req_pte}){policy_tag}.'
                if met
                else f'Required PTE Academic: {req_pte}{policy_tag} · Your PTE: {profile.pte_overall} · Improvement Required: {gap_pte_cmp}.'
            )
            comparisons.append({
                'label': f'PTE Academic Overall{policy_tag}',
                'required': str(req_pte),
                'student': str(profile.pte_overall),
                'gap': 'Met' if met else f'-{gap_pte_cmp} PTE',
                'policy_scope': policy_source,
                'status_color': 'green' if met else 'amber',
                'status_text': 'Satisfied' if met else 'Improvement Required',
                'required_improvement': 'None' if met else f'+{gap_pte_cmp} PTE overall',
                'official_source': resolved_eng_src,
                'reason': pte_reason,
                'met': met,
            })
            if met:
                if pte_notes:
                    band_pending_pass = True
                    reasons.append(
                        f'Your PTE Academic overall score {profile.pte_overall} meets {req_pte}{policy_tag}, '
                        'but component minimums apply and individual component scores are missing in your profile.'
                    )
                else:
                    confirmed_pass = True
                    reasons.append(
                        f'Your PTE Academic score {profile.pte_overall} meets the minimum requirement ({req_pte}){policy_tag}.'
                    )
            else:
                gap_pte = int(req_pte) - int(profile.pte_overall)
                failed_checks.append(
                    f'Required PTE Academic: {req_pte}{policy_tag} · Your PTE: {profile.pte_overall} · Improvement Required: {gap_pte}.'
                )
        else:
            unverified_course_checks.append(
                f'Your PTE Academic score ({profile.pte_overall}) was provided, but no verified PTE requirement is published for this course.'
            )

    if confirmed_pass:
        reasons.extend(failed_checks)
        reasons.extend(unverified_course_checks)
        return STATUS_ELIGIBLE, STATE_PASS, reasons, comparisons, True, False

    if band_pending_pass and not failed_band:
        reasons.extend(failed_checks)
        reasons.extend(unverified_course_checks)
        return STATUS_PROFILE_INCOMPLETE, STATE_UNKNOWN, reasons, comparisons, True, True

    if failed_checks:
        return STATUS_NOT_ELIGIBLE, STATE_FAIL, failed_checks, comparisons, True, False

    if not has_any_english_req:
        return STATUS_INSUFFICIENT_INFO, STATE_UNKNOWN, unverified_course_checks, comparisons, False, False

    # Course has published requirement for another test only (e.g. student gave PTE, course only lists IELTS) — no fabricated equivalence
    return STATUS_PROFILE_INCOMPLETE, STATE_UNKNOWN, unverified_course_checks, comparisons, True, True


def _evaluate_scholarships(profile, course, scholarships=None):
    """Evaluate verified scholarships separately from admission eligibility."""
    items = list(scholarships) if scholarships is not None else []
    if not items and not course.scholarship_details:
        return (
            'Scholarship information not published',
            'Scholarship information not published by this program. Check the official university scholarship page.',
            [],
        )

    evaluated_list = []
    any_met = False
    any_unmet = False
    for s in items:
        if s.min_gpa_cgpa is not None and profile is not None:
            scale = (s.grading_scale or '').lower()
            student_val = None
            if '4' in scale and profile.bachelor_cgpa is not None:
                student_val = profile.bachelor_cgpa
            elif '5' in scale:
                student_val = profile.hsc_gpa
            elif profile.bachelor_cgpa is not None and s.min_gpa_cgpa <= Decimal('4.00'):
                student_val = profile.bachelor_cgpa
            elif s.min_gpa_cgpa <= Decimal('5.00'):
                student_val = profile.hsc_gpa

            if student_val is not None:
                met = student_val >= s.min_gpa_cgpa
                any_met = any_met or met
                any_unmet = any_unmet or (not met)
                status_text = (
                    f'Meets listed GPA ({s.min_gpa_cgpa:.2f})'
                    if met
                    else f'Below listed GPA ({s.min_gpa_cgpa:.2f})'
                )
            else:
                status_text = 'Check specific scholarship criteria'
        else:
            status_text = 'Verify eligibility on official scholarship page'
        evaluated_list.append({'name': s.name, 'status': status_text})

    if items:
        if any_met:
            summary_status = 'Scholarship check: Scholarship requirements matched for listed award(s)'
        elif any_unmet and not any_met:
            summary_status = 'Scholarship check: Scholarship requirements not met for listed award(s)'
        else:
            summary_status = f'Scholarship check: Scholarship conditions pending ({len(items)} award(s))'
        note = 'Scholarship eligibility is evaluated separately from admission eligibility and often has separate deadlines.'
        return summary_status, note, evaluated_list

    return (
        'Scholarship check: Scholarship conditions pending',
        'Scholarship information is listed; confirm your eligibility separately on the official scholarship page.',
        [],
    )


def _check_subject_prerequisites(profile, course):
    """Return (STATE_PASS|STATE_UNKNOWN, missing_label, reason) for undergraduate/subject prerequisites."""
    prereq_blob = ' '.join(
        filter(None, [course.subject_prerequisites or '', course.academic_background_requirements or ''])
    ).strip()
    if not prereq_blob:
        return STATE_PASS, '', ''
    if re.search(
        r'\b(mathematics|maths|higher\s+math|additional\s+math|calculus|physics|chemistry|biology)\b',
        prereq_blob,
        re.I,
    ):
        return (
            STATE_UNKNOWN,
            'Required HSC / prior subject grade (e.g. Mathematics)',
            f"Published prerequisite ({prereq_blob[:120]}) requires subject/grade verification not recorded in your profile.",
        )
    return STATE_PASS, '', ''


def evaluate_course_eligibility(
    profile,
    course,
    scholarships=None,
    academic_requirements=None,
    student_english_bands=None,
    resolved_policies=None,
    lightweight=False,
):
    """
    Evaluate preliminary course eligibility using strict PASS / FAIL / UNKNOWN checks
    across five independent categories (academic, english, subject, teaching_language, financial),
    resolved university/faculty/degree policies, and standardized statuses:
    Verified Match, Potential Match, More Information Required, Improvement Required, or Not Eligible.
    """
    acad_reqs = (
        academic_requirements
        if academic_requirements is not None
        else getattr(course, 'prefetched_academic_requirements', None)
    )
    if acad_reqs is None:
        acad_reqs = list(course.academic_requirements.all())

    if resolved_policies is None:
        resolved_policies = resolve_effective_course_policies(course)

    has_verified_source = bool(
        getattr(course, 'is_verified', False)
        and (getattr(course, 'official_source_url', '') or '').strip()
        and getattr(course, 'verification_date', None) is not None
    )
    teaching_lang = (resolved_policies.get('teaching_language') or getattr(course, 'teaching_language', '') or '').strip()
    teaching_lang_unknown = teaching_lang in ('', 'Unknown', getattr(Course, 'TEACHING_LANG_UNKNOWN', 'Unknown'))
    non_english_medium = teaching_lang in ('Korean', 'Other', getattr(Course, 'TEACHING_LANG_KOREAN', 'Korean'))

    academic_status, academic_state, academic_reasons, academic_comparisons, has_academic_req, acad_missing_data = _evaluate_academic(
        profile, course, resolved_policies=resolved_policies
    )
    english_status, english_state, english_reasons, english_comparisons, has_english_req, eng_profile_missing = _evaluate_english(
        profile, course, student_english_bands=student_english_bands, resolved_policies=resolved_policies
    )
    prereq_state, prereq_missing_label, prereq_reason = _check_subject_prerequisites(profile, course)
    scholarship_status, scholarship_note, scholarship_items = (
        ('', '', [])
        if lightweight
        else _evaluate_scholarships(profile, course, scholarships=scholarships)
    )
    subject_match = evaluate_subject_match(profile, course, academic_requirements=acad_reqs)

    has_bachelor = _has_bachelor_background(profile)
    priority_level = Course.DEGREE_MASTERS if has_bachelor else Course.DEGREE_BACHELORS
    is_priority_degree = course.degree_level == priority_level
    degree_mismatch = (
        profile is not None
        and (
            (not has_bachelor and course.degree_level in (Course.DEGREE_MASTERS, Course.DEGREE_DOCTORAL))
            or (has_bachelor and course.degree_level == Course.DEGREE_BACHELORS)
        )
    )

    subject_unmet = subject_match['applies'] and subject_match['subject_status'] == 'unmet'
    subject_score = subject_match.get('score', 0)
    subj_cat = subject_match.get('category', '')

    is_eligible_for_display = True
    result_group = 'matched'

    if degree_mismatch or subject_unmet:
        overall_status = STATUS_NOT_ELIGIBLE
        is_eligible_for_display = False
        result_group = 'excluded'
        status_label = STATUS_LABELS[STATUS_NOT_ELIGIBLE]
        internal_status = INTERNAL_DEGREE_NOT_ELIGIBLE if degree_mismatch else INTERNAL_SUBJECT_NOT_MET
        match_status = 'degree_level_not_eligible' if degree_mismatch else 'subject_not_met'
    elif academic_state == STATE_FAIL or english_state == STATE_FAIL:
        # Band failure -> Requirements Not Met; pure numeric GPA/IELTS/PTE below threshold -> Improvement Required
        is_band_fail = any('band' in c.get('label', '').lower() and not c.get('met') for c in english_comparisons)
        overall_status = STATUS_NOT_ELIGIBLE if is_band_fail else STATUS_IMPROVEMENT_REQUIRED
        is_eligible_for_display = False
        result_group = 'excluded'
        status_label = STATUS_LABELS[overall_status]
        internal_status = INTERNAL_LANGUAGE_NOT_MET if english_state == STATE_FAIL else INTERNAL_ACADEMIC_NOT_MET
        match_status = 'english_not_met' if english_state == STATE_FAIL else 'academic_not_met'
    elif not has_verified_source:
        # Never report Meets Verified Criteria when source URL, is_verified, or verification_date is missing
        overall_status = STATUS_INSUFFICIENT_INFO
        internal_status = INTERNAL_INSUFFICIENT
        match_status = 'unverified_source'
        status_label = STATUS_LABELS[STATUS_INSUFFICIENT_INFO]
        result_group = 'verification'
    elif eng_profile_missing or prereq_state == STATE_UNKNOWN or (
        subject_match['applies'] and subj_cat == MATCH_SUBJECT_NOT_PROVIDED
    ):
        overall_status = STATUS_PROFILE_INCOMPLETE
        internal_status = INTERNAL_PROFILE_INCOMPLETE
        match_status = 'profile_incomplete'
        status_label = STATUS_LABELS[STATUS_PROFILE_INCOMPLETE]
        result_group = 'verification'
    elif non_english_medium:
        # Non-English medium requires explicit target language confirmation (e.g. TOPIK/Korean)
        overall_status = STATUS_INSUFFICIENT_INFO
        internal_status = INTERNAL_INSUFFICIENT
        match_status = 'non_english_track_verification_required'
        status_label = STATUS_LABELS[STATUS_INSUFFICIENT_INFO]
        result_group = 'verification'
    elif teaching_lang_unknown:
        # Unknown teaching language NEVER qualifies for Verified Match, but may receive
        # Potential Match when documented academic, English, and compatible subject criteria pass.
        if academic_state == STATE_PASS and english_state == STATE_PASS and (
            not subject_match['applies'] or subj_cat in (MATCH_STRONG, MATCH_RELATED, MATCH_POTENTIAL_ADDITIONAL, MATCH_NEEDS_VERIFICATION)
        ):
            overall_status = STATUS_POTENTIALLY_ELIGIBLE
            internal_status = INTERNAL_POTENTIAL
            match_status = 'potential_teaching_language_unverified'
            status_label = STATUS_LABELS[STATUS_POTENTIALLY_ELIGIBLE]
            result_group = 'matched'
        else:
            overall_status = STATUS_INSUFFICIENT_INFO
            internal_status = INTERNAL_INSUFFICIENT
            match_status = 'teaching_language_unverified'
            status_label = STATUS_LABELS[STATUS_INSUFFICIENT_INFO]
            result_group = 'verification'
    elif not has_academic_req and not has_english_req and not (
        subject_match['applies'] and subj_cat in (MATCH_STRONG, MATCH_RELATED, MATCH_POTENTIAL_ADDITIONAL)
    ):
        overall_status = STATUS_INSUFFICIENT_INFO
        internal_status = INTERNAL_INSUFFICIENT
        match_status = MATCH_NEEDS_VERIFICATION
        status_label = STATUS_LABELS[STATUS_INSUFFICIENT_INFO]
        result_group = 'verification'
    elif academic_state == STATE_PASS and english_state == STATE_PASS:
        result_group = 'matched'
        if subject_match['applies']:
            if subj_cat == MATCH_STRONG:
                overall_status = STATUS_ELIGIBLE
                internal_status = INTERNAL_MEETS
                match_status = MATCH_STRONG
                status_label = STATUS_LABELS[STATUS_ELIGIBLE]
            elif subj_cat in (MATCH_RELATED, MATCH_POTENTIAL_ADDITIONAL):
                overall_status = STATUS_POTENTIALLY_ELIGIBLE
                internal_status = INTERNAL_POTENTIAL
                match_status = subj_cat
                status_label = STATUS_LABELS[STATUS_POTENTIALLY_ELIGIBLE]
            else:
                overall_status = STATUS_INSUFFICIENT_INFO
                internal_status = INTERNAL_INSUFFICIENT
                match_status = MATCH_NEEDS_VERIFICATION
                status_label = STATUS_LABELS[STATUS_INSUFFICIENT_INFO]
                result_group = 'verification'
        else:
            overall_status = STATUS_ELIGIBLE
            internal_status = INTERNAL_MEETS
            match_status = 'meets_verified_criteria'
            status_label = STATUS_LABELS[STATUS_ELIGIBLE]
    elif academic_state == STATE_PASS or english_state == STATE_PASS or (
        subject_match['applies'] and subj_cat in (MATCH_STRONG, MATCH_RELATED, MATCH_POTENTIAL_ADDITIONAL)
    ):
        overall_status = STATUS_POTENTIALLY_ELIGIBLE
        internal_status = INTERNAL_POTENTIAL
        match_status = subj_cat if subject_match['applies'] and subj_cat else 'potential_match'
        status_label = STATUS_LABELS[STATUS_POTENTIALLY_ELIGIBLE]
        result_group = 'matched'
    else:
        overall_status = STATUS_INSUFFICIENT_INFO
        internal_status = INTERNAL_INSUFFICIENT
        match_status = MATCH_NEEDS_VERIFICATION
        status_label = STATUS_LABELS[STATUS_INSUFFICIENT_INFO]
        result_group = 'verification'

    if lightweight:
        return {
            'course_id': course.pk,
            'overall_status': overall_status,
            'internal_status': internal_status,
            'result_group': result_group,
            'is_eligible_for_display': is_eligible_for_display,
            'match_status': match_status,
            'status_label': status_label,
            'subject_status': subject_match['subject_status'],
            'subject_category': subj_cat,
            'subject_score': subject_score,
            'is_priority_degree': is_priority_degree,
        }

    subject_reasons = list(subject_match.get('explanation') or []) if subject_match['applies'] else []
    reasons = subject_reasons + list(academic_reasons) + list(english_reasons)
    if prereq_reason:
        reasons.append(prereq_reason)
    if not has_verified_source:
        reasons.append(
            'Official course verification is incomplete (missing verified flag, official source URL, or verification date).'
        )
    if teaching_lang_unknown:
        reasons.append(
            'Teaching language is not verified on the official course page or university policy and is marked Unknown.'
        )
    elif non_english_medium:
        reasons.append(
            f'Published teaching language is {teaching_lang}; confirm language-track requirements before applying.'
        )
    if resolved_policies.get('english_exemptions'):
        reasons.append(f"Official English exemption note: {resolved_policies['english_exemptions']}")
    if resolved_policies.get('provenance_items'):
        scope_map = {'degree_level': 'degree-level', 'university': 'university-wide', 'faculty': 'faculty-level', 'department': 'department-level', 'campus': 'campus-level'}
        for p_item in resolved_policies['provenance_items'][:3]:
            src_txt = p_item.get('official_source_url') or p_item.get('source_document') or ''
            sc_lbl = scope_map.get(p_item.get('policy_scope'), p_item.get('policy_scope'))
            reasons.append(
                f"Inherited {sc_lbl} policy ({p_item.get('criterion')}): {src_txt}".strip()
            )
    if course.moi_policy in (Course.MOI_ACCEPTED, Course.MOI_CONDITIONAL) and (
        profile is None or not profile.has_english_test
    ):
        moi_note = f' ({course.moi_notes})' if course.moi_notes else ''
        reasons.append(
            f'Official MOI policy: {course.get_moi_policy_display()}{moi_note}. '
            'Confirm whether your Bangladeshi institution meets all published MOI conditions.'
        )
    if getattr(course, 'topik_requirement', ''):
        reasons.append(f"Korean proficiency noted: {course.topik_requirement}.")
    if getattr(course, 'toefl_requirement', '') and (profile is None or not profile.has_english_test):
        reasons.append(f"Alternative accepted English test listed: {course.toefl_requirement}.")
    if getattr(course, 'duolingo_requirement', '') and (profile is None or not profile.has_english_test):
        reasons.append(f"Alternative accepted English test listed: {course.duolingo_requirement}.")

    if overall_status == STATUS_ELIGIBLE:
        if subject_match['applies'] and subject_match['explanation']:
            summary = subject_match['explanation'][0]
        else:
            summary = 'Your verified profile meets all published mandatory requirements checked for this course.'
    elif overall_status == STATUS_PROFILE_INCOMPLETE:
        summary = (
            'Your profile is missing required details (such as English score, Subject/Major, band scores, '
            'or prerequisite subject grades) needed to complete this check.'
        )
    elif overall_status == STATUS_INSUFFICIENT_INFO:
        summary = (
            'University course requirements or official source verification data are currently incomplete. '
            'Please verify directly on the official university website.'
        )
    elif overall_status == STATUS_POTENTIALLY_ELIGIBLE:
        if teaching_lang_unknown and academic_state == STATE_PASS and english_state == STATE_PASS:
            summary = (
                'Your documented academic and English scores meet published thresholds, while official teaching language '
                'verification is still pending.'
            )
        elif subject_match['applies'] and subject_match['explanation']:
            summary = subject_match['explanation'][0]
        else:
            summary = (
                'Some published criteria align, while remaining academic or course-specific conditions require verification.'
            )
    elif overall_status == STATUS_IMPROVEMENT_REQUIRED:
        summary = 'One or more scores or GPAs in your profile are below the published minimum requirement.'
    else:
        if subject_unmet and subject_match['explanation']:
            summary = subject_match['explanation'][0]
        else:
            summary = 'Your current profile does not meet one or more verified published minimum requirements for this program.'

    lang_src_url = (resolved_policies.get('teaching_language_source_url') or course.official_source_url or '').strip()
    lang_is_inferred = resolved_policies.get('teaching_language_status') == 'inferred_unverified'
    lang_verif_status = resolved_policies.get('teaching_language_status') or (
        'unknown' if teaching_lang_unknown else 'policy_verified'
    )
    eff_ann = resolved_policies.get('tuition_annual_fee')
    eff_sem = resolved_policies.get('tuition_semester_fee')
    eff_tot = resolved_policies.get('tuition_total_fee')
    eff_curr = (resolved_policies.get('tuition_currency') or '').strip()
    has_tuition_info = any(v is not None for v in (eff_ann, eff_sem, eff_tot))
    has_scholarship_info = bool(scholarship_items or (course.scholarship_details or '').strip())
    fin_src_url = (
        getattr(course, 'tuition_source_url', '')
        or resolved_policies.get('tuition_source_url')
        or course.official_source_url
        or ''
    ).strip()

    subject_comparisons = []
    if subject_match['applies'] and subject_match.get('student_subject_raw'):
        accepted_disp = (
            ', '.join(subject_match.get('accepted_subjects') or [])
            or ('Any discipline' if subject_match.get('any_discipline') else 'See official entry requirements')
        )
        subj_ok = subject_match['subject_status'] in ('met', 'conditional')
        subj_color = (
            'green' if subj_cat == MATCH_STRONG
            else ('amber' if subj_cat in (MATCH_RELATED, MATCH_POTENTIAL_ADDITIONAL)
                  else ('red' if subject_unmet else 'grey'))
        )
        subj_status_txt = (
            'Satisfied' if subj_cat == MATCH_STRONG
            else ('Related / Condition Check' if subj_cat in (MATCH_RELATED, MATCH_POTENTIAL_ADDITIONAL)
                  else ('Not Satisfied' if subject_unmet else 'Unavailable'))
        )
        subj_imp = (
            'None' if subj_cat == MATCH_STRONG
            else ('; '.join(subject_match.get('additional_requirements') or []) or 'Confirm bridging/background condition' if subj_ok
                  else ('Requires matching Bachelor discipline' if subject_unmet else 'Verify official subject rule'))
        )
        subj_src = (subject_match.get('evidence_sources') or [course.entry_requirements_source_url or course.official_source_url or ''])[0]
        subj_reason = (subject_match.get('explanation') or [''])[0]
        subject_comparisons.append({
            'label': "Bachelor's Subject / Major",
            'required': accepted_disp,
            'student': subject_match.get('student_subject_normalized') or subject_match.get('student_subject_raw'),
            'gap': 'Met' if subj_ok else ('Incompatible background' if subject_unmet else 'Check required'),
            'status_color': subj_color,
            'status_text': subj_status_txt,
            'required_improvement': subj_imp,
            'official_source': subj_src or '',
            'reason': subj_reason,
            'met': subj_ok,
        })

    lang_status_color = 'grey' if teaching_lang_unknown else ('amber' if non_english_medium else 'green')
    lang_status_text = (
        'Inferred (Unverified)' if lang_is_inferred
        else ('Unavailable' if teaching_lang_unknown else ('Confirm Language Track' if non_english_medium else 'Satisfied (Verified)'))
    )
    lang_req_display = (
        f'{teaching_lang} (Verified)' if not teaching_lang_unknown and not non_english_medium
        else (f'{teaching_lang} track' if non_english_medium else 'Verified English medium of instruction')
    )
    lang_stu_display = (
        f"English test ({profile.ielts_overall:.1f} IELTS)" if profile is not None and profile.ielts_overall is not None
        else (f"English test ({profile.pte_overall} PTE)" if profile is not None and profile.pte_overall is not None else 'English-medium applicant')
    )
    lang_reason = (
        'Verified English-taught instruction on official university/course evidence.'
        if lang_status_color == 'green'
        else (
            f'Published medium is {teaching_lang}; confirm language-track criteria.'
            if non_english_medium
            else 'Official medium of instruction is unverified at course level (does not block Potential Match).'
        )
    )
    extra_comparisons = [
        {
            'label': 'Teaching Language Verification',
            'required': lang_req_display,
            'student': lang_stu_display,
            'gap': 'Verified' if lang_status_color == 'green' else ('Track check' if non_english_medium else 'Unverified'),
            'status_color': lang_status_color,
            'status_text': lang_status_text,
            'required_improvement': 'None' if lang_status_color == 'green' else 'Confirm official medium of instruction',
            'official_source': lang_src_url,
            'reason': lang_reason,
            'met': lang_status_color == 'green',
        },
        {
            'label': 'International Tuition & Funding',
            'required': (
                f"{eff_curr} {eff_ann:,.0f}/yr" if eff_ann is not None and eff_curr
                else (f"{eff_curr} {eff_sem:,.0f}/sem" if eff_sem is not None and eff_curr
                      else (f"{eff_curr} {eff_tot:,.0f} total" if eff_tot is not None and eff_curr else 'Not yet published on official portal'))
            ),
            'student': 'Financial check (informational)',
            'gap': 'Published' if has_tuition_info else 'Not Published',
            'status_color': 'green' if has_tuition_info else 'grey',
            'status_text': 'Available' if has_tuition_info else 'Unavailable',
            'required_improvement': 'None (missing fee does not reject eligibility)' if not has_tuition_info else 'Review fee schedule & scholarship deadlines',
            'official_source': fin_src_url,
            'reason': 'Tuition and scholarship availability are evaluated separately from academic/English admission eligibility.',
            'met': has_tuition_info,
        },
    ]

    all_comparisons = subject_comparisons + academic_comparisons + english_comparisons + extra_comparisons
    matched_reqs = [c['label'] for c in all_comparisons if c.get('met')]
    unmet_reqs = [
        c['label'] for c in all_comparisons
        if not c.get('met') and c.get('status_color') in ('red', 'amber')
    ]

    missing_student_info = []
    missing_uni_info = []
    if profile is not None and not profile.has_english_test:
        missing_student_info.append('English proficiency score (IELTS or PTE)')
    elif eng_profile_missing:
        missing_student_info.append('Individual English test band scores / matching test type')
    if prereq_missing_label:
        missing_student_info.append(prereq_missing_label)
    if subject_match['applies'] and subject_match.get('category') == MATCH_SUBJECT_NOT_PROVIDED:
        missing_student_info.append("Bachelor's Subject / Major")

    if not has_academic_req or acad_missing_data:
        missing_uni_info.append('Verified Bangladesh-equivalent academic threshold')
    if not has_english_req:
        missing_uni_info.append('Verified IELTS / PTE minimum requirement')
    if not has_verified_source:
        missing_uni_info.append('Verified official course source & verification date')
    if teaching_lang_unknown:
        missing_uni_info.append('Verified teaching language')
    elif non_english_medium:
        missing_uni_info.append(f'Confirmation of {teaching_lang}-medium proficiency')
    if not has_tuition_info:
        missing_uni_info.append('Official international tuition fee schedule')
    if not has_scholarship_info:
        missing_uni_info.append('Official scholarship details')

    missing_reqs = list(missing_student_info) + [
        item for item in missing_uni_info
        if item not in ('Verified IELTS / PTE minimum requirement', 'Official international tuition fee schedule', 'Official scholarship details')
    ]

    evaluation_categories = {
        'academic': {
            'state': academic_state,
            'status_color': 'green' if academic_state == STATE_PASS else ('red' if academic_state == STATE_FAIL else 'grey'),
            'status_label': 'Satisfied' if academic_state == STATE_PASS else ('Not Satisfied' if academic_state == STATE_FAIL else 'Unavailable'),
            'reason': academic_reasons[0] if academic_reasons else 'Academic criteria evaluated.',
        },
        'english': {
            'state': english_state,
            'status_color': (
                'green' if english_state == STATE_PASS
                else ('red' if any(c.get('status_color') == 'red' for c in english_comparisons)
                      else ('amber' if english_state == STATE_FAIL else 'grey'))
            ),
            'status_label': 'Satisfied' if english_state == STATE_PASS else ('Not Satisfied' if english_state == STATE_FAIL else 'More Information Required'),
            'reason': english_reasons[0] if english_reasons else 'English proficiency criteria evaluated.',
        },
        'subject': {
            'state': (
                STATE_FAIL if subject_unmet
                else (STATE_PASS if not subject_match['applies'] or subj_cat in (MATCH_STRONG, MATCH_RELATED, MATCH_POTENTIAL_ADDITIONAL) else STATE_UNKNOWN)
            ),
            'status_color': (
                'red' if subject_unmet
                else ('green' if (not subject_match['applies'] or subj_cat == MATCH_STRONG)
                      else ('amber' if subj_cat in (MATCH_RELATED, MATCH_POTENTIAL_ADDITIONAL) else 'grey'))
            ),
            'status_label': (
                'Not Required (General)' if not subject_match['applies']
                else (subject_match.get('category_label') or 'Checked')
            ),
            'reason': (subject_match.get('explanation') or ['Subject compatibility checked.'])[0],
        },
        'teaching_language': {
            'status': lang_verif_status,
            'value': teaching_lang or 'Unknown',
            'verified': (not teaching_lang_unknown and not non_english_medium and lang_verif_status in ('direct_verified', 'policy_verified')),
            'status_color': lang_status_color,
            'status_label': lang_status_text,
            'official_source': lang_src_url,
            'reason': lang_reason,
        },
        'financial': {
            'status': 'published' if has_tuition_info else 'not_published',
            'has_tuition': has_tuition_info,
            'annual_tuition': str(eff_ann) if eff_ann is not None else '',
            'semester_tuition': str(eff_sem) if eff_sem is not None else '',
            'total_tuition': str(eff_tot) if eff_tot is not None else '',
            'currency': eff_curr,
            'has_scholarship_info': has_scholarship_info,
            'status_color': 'green' if has_tuition_info else 'grey',
            'status_label': 'Fee Published' if has_tuition_info else 'Fee Not Published',
            'official_source': fin_src_url,
            'reason': scholarship_status,
        },
    }

    checks = {
        'source_verification': STATE_PASS if has_verified_source else STATE_UNKNOWN,
        'teaching_language': STATE_UNKNOWN if (teaching_lang_unknown or non_english_medium) else STATE_PASS,
        'academic': academic_state,
        'english': english_state,
        'prerequisites': prereq_state,
        'subject': evaluation_categories['subject']['state'],
    }

    return {
        'course_id': course.pk,
        'overall_status': overall_status,
        'internal_status': internal_status,
        'result_group': result_group,
        'is_eligible_for_display': is_eligible_for_display,
        'match_status': match_status,
        'status_label': status_label,
        'checks': checks,
        'evaluation_categories': evaluation_categories,
        'academic_status': academic_status,
        'academic_status_label': STATUS_LABELS.get(academic_status, 'More Information Required'),
        'english_status': english_status,
        'english_status_label': STATUS_LABELS.get(english_status, 'More Information Required'),
        'subject_status': subject_match['subject_status'],
        'subject_category': subject_match['category'],
        'subject_category_label': subject_match['category_label'],
        'subject_score': subject_score,
        'subject_additional_requirements': subject_match.get('additional_requirements') or [],
        'evidence_sources': subject_match.get('evidence_sources') or [],
        'evidence_rule_ids': subject_match.get('evidence_rule_ids') or [],
        'scholarship_status': scholarship_status,
        'scholarship_note': scholarship_note,
        'scholarship_items': scholarship_items,
        'matched_requirements': matched_reqs,
        'unmet_requirements': unmet_reqs,
        'missing_requirements': missing_reqs,
        'missing_student_information': missing_student_info,
        'missing_university_information': missing_uni_info,
        'summary': summary,
        'reasons': reasons,
        'comparisons': all_comparisons,
        'effective_teaching_language': teaching_lang or 'Unknown',
        'effective_tuition_fee': str(resolved_policies['tuition_annual_fee']) if resolved_policies.get('tuition_annual_fee') is not None else '',
        'effective_semester_tuition_fee': str(resolved_policies['tuition_semester_fee']) if resolved_policies.get('tuition_semester_fee') is not None else '',
        'effective_total_program_fee': str(resolved_policies['tuition_total_fee']) if resolved_policies.get('tuition_total_fee') is not None else '',
        'effective_tuition_currency': resolved_policies.get('tuition_currency') or '',
        'inherited_policies': resolved_policies.get('provenance_items') or [],
        'pathway_option': resolved_policies.get('pathway_option') or '',
        'bd_three_year_bachelor_policy': resolved_policies.get('bd_three_year_bachelor_policy') or 'unspecified',
        'is_priority_degree': is_priority_degree,
        'disclaimer': ADMISSION_DISCLAIMER,
    }


def evaluate_university_recommendation(profile, university, courses, scholarships=None, lightweight=False):
    """Evaluate separated program counts, deduped retained courses, and sorting key for a university."""
    has_bachelor = _has_bachelor_background(profile)
    priority_level = Course.DEGREE_MASTERS if has_bachelor else Course.DEGREE_BACHELORS
    unique_courses = deduplicate_courses_in_memory(list(courses))

    uni_wide_schols = []
    by_course_schols = {}
    if not lightweight:
        for s in (scholarships or ()):
            if s.course_id is None:
                uni_wide_schols.append(s)
            else:
                by_course_schols.setdefault(s.course_id, []).append(s)

    uni_pols = None
    if university is not None:
        raw_pols = getattr(university, 'prefetched_admission_policies', None)
        if raw_pols is not None:
            uni_pols = sorted(
                raw_pols,
                key=lambda p: (SCOPE_PRECEDENCE.get(p.policy_scope, 9), 0 if p.applicant_country == 'Bangladesh' else 1, -p.id),
            )

    course_evals = []
    for course in unique_courses:
        if university is not None and getattr(course, 'university_id', None) == getattr(university, 'pk', None):
            course.university = university
        course_pols = (
            resolve_effective_course_policies(course, policies=uni_pols, pre_sorted=True)
            if uni_pols is not None
            else None
        )
        if lightweight:
            ev = evaluate_course_eligibility(profile, course, resolved_policies=course_pols, lightweight=True)
        else:
            c_schols = by_course_schols.get(course.pk)
            course_scholarships = (uni_wide_schols + c_schols) if c_schols else uni_wide_schols
            ev = evaluate_course_eligibility(profile, course, scholarships=course_scholarships, resolved_policies=course_pols)
        course_evals.append((course, ev))

    retained_pairs = [
        (course, ev) for course, ev in course_evals
        if profile is None or ev.get('is_eligible_for_display', True)
    ]
    retained_courses = [course for course, _ in retained_pairs]

    # Single source of truth for separated per-university counts (Task 5)
    relevant_all = [
        (course, ev) for course, ev in course_evals
        if course.degree_level == priority_level
    ] or course_evals
    total_available_count = len(relevant_all)
    verified_matches_count = sum(1 for _, ev in relevant_all if ev['overall_status'] == STATUS_ELIGIBLE)
    potential_matches_count = sum(1 for _, ev in relevant_all if ev['overall_status'] == STATUS_POTENTIALLY_ELIGIBLE)
    profile_incomplete_count = sum(1 for _, ev in relevant_all if ev['overall_status'] == STATUS_PROFILE_INCOMPLETE)
    requirements_not_met_count = sum(
        1 for _, ev in relevant_all
        if ev['overall_status'] in (STATUS_NOT_ELIGIBLE, STATUS_IMPROVEMENT_REQUIRED)
    )
    insufficient_info_count = sum(1 for _, ev in relevant_all if ev['overall_status'] == STATUS_INSUFFICIENT_INFO)

    matched_only_count = verified_matches_count + potential_matches_count
    verification_group_count = profile_incomplete_count + insufficient_info_count
    best_subject_score = max(
        (ev.get('subject_score', 0) for _, ev in relevant_all if ev.get('is_eligible_for_display', True)),
        default=0,
    )
    strong_or_related_count = sum(
        1 for _, ev in relevant_all
        if ev.get('is_eligible_for_display', True) and ev.get('subject_category') in (MATCH_STRONG, MATCH_RELATED)
    )

    if verified_matches_count > 0:
        uni_status = STATUS_ELIGIBLE
    elif potential_matches_count > 0:
        uni_status = STATUS_POTENTIALLY_ELIGIBLE
    elif profile_incomplete_count > 0:
        uni_status = STATUS_PROFILE_INCOMPLETE
    elif insufficient_info_count > 0:
        uni_status = STATUS_INSUFFICIENT_INFO
    else:
        uni_status = STATUS_NOT_ELIGIBLE
    uni_label = STATUS_LABELS[uni_status]

    rank_tuple = (
        0 if retained_pairs else 1,
        STATUS_PRIORITY[uni_status],
        -verified_matches_count,
        -potential_matches_count,
        -best_subject_score,
        -strong_or_related_count,
        university.qs_ranking if university.qs_ranking is not None else 999999,
        university.name.lower(),
    )

    return {
        'university_id': university.slug,
        'overall_status': uni_status,
        'match_status': uni_status,
        'status_label': uni_label,
        'total_available_count': total_available_count,
        'verified_matches_count': verified_matches_count,
        'potential_matches_count': potential_matches_count,
        'profile_incomplete_count': profile_incomplete_count,
        'requirements_not_met_count': requirements_not_met_count,
        'insufficient_info_count': insufficient_info_count,
        'priority_courses_count': len([p for p in retained_pairs if p[0].degree_level == priority_level]),
        'matching_courses_count': matched_only_count,
        'matched_courses_count': matched_only_count,
        'verification_courses_count': verification_group_count,
        'total_courses_count': len(retained_courses),
        'excluded_courses_count': requirements_not_met_count,
        'eligible_count': verified_matches_count,
        'potentially_eligible_count': potential_matches_count,
        'best_subject_score': best_subject_score,
        'strong_or_related_count': strong_or_related_count,
        'sort_key': rank_tuple,
        'retained_courses': retained_courses,
        'course_evaluations': {course.pk: ev for course, ev in course_evals},
    }


def persist_profile_eligibility_results(profile, evaluated_courses):
    """Store or update EligibilityResult rows in bulk for fast SQLite/Postgres profile saves."""
    if profile is None or not profile.pk or not evaluated_courses:
        return
    course_ids = [course.pk for course, _ev in evaluated_courses]
    with transaction.atomic():
        existing_map = {
            row.course_id: row
            for row in EligibilityResult.objects.filter(
                student_profile=profile,
                course_id__in=course_ids,
            )
        }
        to_create = []
        to_update = []
        for course, ev in evaluated_courses:
            fields = {
                'overall_status': ev['overall_status'],
                'overall_match_status': ev.get('match_status', ''),
                'academic_status': ev['academic_status'],
                'english_status': ev['english_status'],
                'subject_status': ev.get('subject_status', '')[:32],
                'subject_match_category': ev.get('subject_category_label', '')[:64],
                'scholarship_status': ev['scholarship_status'][:64],
                'matched_requirements': '; '.join(ev.get('matched_requirements') or []),
                'unmet_requirements': '; '.join(ev.get('unmet_requirements') or []),
                'missing_requirements': '; '.join(ev.get('missing_requirements') or []),
                'evidence_summary': ev.get('evidence_sources') or [],
                'assessment_version': '2.1',
                'explanation': '\n'.join(ev['reasons']),
            }
            existing = existing_map.get(course.pk)
            if existing is None:
                to_create.append(EligibilityResult(student_profile=profile, course=course, **fields))
            else:
                for k, v in fields.items():
                    setattr(existing, k, v)
                to_update.append(existing)
        if to_create:
            EligibilityResult.objects.bulk_create(to_create, batch_size=1000)
        if to_update:
            EligibilityResult.objects.bulk_update(
                to_update,
                [
                    'overall_status',
                    'overall_match_status',
                    'academic_status',
                    'english_status',
                    'subject_status',
                    'subject_match_category',
                    'scholarship_status',
                    'matched_requirements',
                    'unmet_requirements',
                    'missing_requirements',
                    'evidence_summary',
                    'assessment_version',
                    'explanation',
                ],
                batch_size=1000,
            )


class UniversityMatchingService:
    """Course-first, profile-aware matching service grouped by university."""

    @staticmethod
    def match_university(profile, university, courses, scholarships=None, lightweight=False):
        return evaluate_university_recommendation(
            profile,
            university,
            courses,
            scholarships=scholarships,
            lightweight=lightweight,
        )

    @staticmethod
    def match_course(profile, course, scholarships=None):
        return evaluate_course_eligibility(
            profile,
            course,
            scholarships=scholarships,
        )
