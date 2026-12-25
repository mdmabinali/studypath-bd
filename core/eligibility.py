from decimal import Decimal

from django.db import transaction

from .models import Course, EligibilityResult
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
STATUS_NOT_ELIGIBLE = EligibilityResult.STATUS_NOT_ELIGIBLE
STATUS_INSUFFICIENT_INFO = EligibilityResult.STATUS_INSUFFICIENT_INFO

STATUS_LABELS = {
    STATUS_ELIGIBLE: 'Profile Match',
    STATUS_POTENTIALLY_ELIGIBLE: 'Conditional Match',
    STATUS_NOT_ELIGIBLE: 'Requirement Not Met',
    STATUS_INSUFFICIENT_INFO: 'Insufficient Information',
}

NO_ENGLISH_NOTICE = (
    'English requirements available — test score not provided. '
    'Recommendations are based on your academic profile. English language proficiency may still be required.'
)

ADMISSION_DISCLAIMER = 'Final admission decisions are made by the respective university.'

STATUS_PRIORITY = {
    STATUS_ELIGIBLE: 0,
    STATUS_POTENTIALLY_ELIGIBLE: 1,
    STATUS_INSUFFICIENT_INFO: 2,
    STATUS_NOT_ELIGIBLE: 3,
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


def _effective_academic_thresholds(course):
    """
    Resolve explicit SSC/HSC/Bachelor GPA thresholds with safe fallback
    to generic min_gpa_cgpa + grading_scale when populated.
    """
    min_ssc = course.min_ssc_gpa
    min_hsc = course.min_hsc_gpa
    min_bachelor = course.min_bachelor_cgpa

    if course.min_gpa_cgpa is not None:
        scale = (course.grading_scale or '').lower()
        val = course.min_gpa_cgpa
        is_foreign_non_equiv = any(
            marker in scale for marker in ('100', 'percent', 'atar', '7.0', '7', 'uk', 'first', '2:1', '2:2', '9.0', '4.3', '4.5', '12')
        )
        if not is_foreign_non_equiv:
            if ('5' in scale or not scale) and course.degree_level == Course.DEGREE_BACHELORS and val <= Decimal('5.00'):
                if min_hsc is None:
                    min_hsc = val
            elif ('4' in scale or not scale) and course.degree_level in (Course.DEGREE_MASTERS, Course.DEGREE_DOCTORAL) and val <= Decimal('4.00'):
                if min_bachelor is None:
                    min_bachelor = val

    return min_ssc, min_hsc, min_bachelor


def _evaluate_academic(profile, course):
    """Evaluate SSC, HSC, and Bachelor's academic criteria against a course."""
    if profile is None:
        return (
            STATUS_INSUFFICIENT_INFO,
            ['Create your academic profile to compare academic requirements.'],
            [],
            False,
        )

    min_ssc, min_hsc, min_bachelor = _effective_academic_thresholds(course)
    has_bachelor = _has_bachelor_background(profile)
    reasons = []
    comparisons = []
    failed = False
    verified_academic_checked = False

    if course.degree_level in (Course.DEGREE_MASTERS, Course.DEGREE_DOCTORAL) and not has_bachelor:
        failed = True
        reasons.append(
            f"{course.get_degree_level_display()} programs require a Bachelor's degree qualification."
        )
        comparisons.append({
            'label': "Bachelor's Qualification",
            'required': 'Completed / Pursuing with CGPA & Year',
            'student': 'Not provided',
            'met': False,
        })

    if min_ssc is not None:
        verified_academic_checked = True
        met = profile.ssc_gpa >= min_ssc
        comparisons.append({
            'label': 'SSC GPA (out of 5.00)',
            'required': f'{min_ssc:.2f}',
            'student': f'{profile.ssc_gpa:.2f}',
            'met': met,
        })
        if not met:
            failed = True
            reasons.append(f'SSC GPA {profile.ssc_gpa:.2f} is below the minimum {min_ssc:.2f}.')
        else:
            reasons.append(f'SSC GPA {profile.ssc_gpa:.2f} meets the minimum {min_ssc:.2f}.')

    if min_hsc is not None:
        verified_academic_checked = True
        met = profile.hsc_gpa >= min_hsc
        comparisons.append({
            'label': 'HSC GPA (out of 5.00)',
            'required': f'{min_hsc:.2f}',
            'student': f'{profile.hsc_gpa:.2f}',
            'met': met,
        })
        if not met:
            failed = True
            reasons.append(f'HSC GPA {profile.hsc_gpa:.2f} is below the minimum {min_hsc:.2f}.')
        else:
            reasons.append(f'HSC GPA {profile.hsc_gpa:.2f} meets the minimum {min_hsc:.2f}.')

    if min_bachelor is not None:
        verified_academic_checked = True
        if has_bachelor:
            met = profile.bachelor_cgpa >= min_bachelor
            comparisons.append({
                'label': "Bachelor's CGPA (out of 4.00)",
                'required': f'{min_bachelor:.2f}',
                'student': f'{profile.bachelor_cgpa:.2f}',
                'met': met,
            })
            if not met:
                failed = True
                reasons.append(
                    f"Bachelor's CGPA {profile.bachelor_cgpa:.2f} is below the minimum {min_bachelor:.2f}."
                )
            else:
                reasons.append(
                    f"Bachelor's CGPA {profile.bachelor_cgpa:.2f} meets the minimum {min_bachelor:.2f}."
                )
        elif course.degree_level not in (Course.DEGREE_MASTERS, Course.DEGREE_DOCTORAL):
            failed = True
            reasons.append(f"Minimum Bachelor's CGPA {min_bachelor:.2f} is required.")

    if failed:
        return STATUS_NOT_ELIGIBLE, reasons, comparisons, verified_academic_checked

    if not verified_academic_checked:
        if course.min_gpa_cgpa is not None and course.grading_scale:
            reasons.append(
                f'Course lists minimum result {course.min_gpa_cgpa:.2f} ({course.grading_scale}); '
                'do not assume automatic GPA equivalence without verifying Bangladesh criteria.'
            )
            return STATUS_POTENTIALLY_ELIGIBLE, reasons, comparisons, False
        reasons.append(
            f'Academic thresholds are not yet published for this program '
            f'(your profile: HSC GPA {profile.hsc_gpa:.2f}'
            f"{f', Bachelor CGPA {profile.bachelor_cgpa:.2f}' if has_bachelor else ''})."
        )
        return STATUS_INSUFFICIENT_INFO, reasons, comparisons, False

    if course.subject_prerequisites or course.academic_background_requirements or course.additional_requirements:
        reasons.append('Verify listed subject prerequisites and academic background requirements.')

    return STATUS_ELIGIBLE, reasons, comparisons, True


def _evaluate_english(profile, course):
    """
    Evaluate English language proficiency across Scenarios A, B, C, and D,
    including individual IELTS band / PTE component checks and Insufficient Information.
    """
    req_ielts = course.min_ielts_overall
    req_pte = course.min_pte_overall

    if profile is None:
        return STATUS_POTENTIALLY_ELIGIBLE, [NO_ENGLISH_NOTICE], [], False

    has_ielts = profile.ielts_overall is not None
    has_pte = profile.pte_overall is not None
    has_any_english_req = req_ielts is not None or req_pte is not None

    if not has_ielts and not has_pte:
        if not has_any_english_req:
            return STATUS_INSUFFICIENT_INFO, [NO_ENGLISH_NOTICE], [], False
        return STATUS_POTENTIALLY_ELIGIBLE, [NO_ENGLISH_NOTICE], [], True

    reasons = []
    comparisons = []
    confirmed_pass = False
    band_pending_pass = False
    failed_checks = []
    unverified_course_checks = []

    if has_ielts:
        if req_ielts is not None:
            met = profile.ielts_overall >= req_ielts
            comparisons.append({
                'label': 'IELTS Overall',
                'required': f'{req_ielts:.1f}',
                'student': f'{profile.ielts_overall:.1f}',
                'met': met,
            })
            if met:
                if _has_ielts_band_requirements(course):
                    band_pending_pass = True
                    reasons.append(
                        f'Your IELTS overall score {profile.ielts_overall:.1f} meets {req_ielts:.1f}, '
                        'but individual band minimums apply and individual band scores are not verified in your profile.'
                    )
                else:
                    confirmed_pass = True
                    reasons.append(
                        f'Your IELTS score {profile.ielts_overall:.1f} meets the minimum requirement ({req_ielts:.1f}).'
                    )
            else:
                failed_checks.append(
                    f'Your IELTS score {profile.ielts_overall:.1f} is below the minimum requirement ({req_ielts:.1f}).'
                )
        else:
            unverified_course_checks.append(
                f'Your IELTS score ({profile.ielts_overall:.1f}) was provided, but no verified IELTS requirement is published for this course.'
            )

    if has_pte:
        if req_pte is not None:
            met = profile.pte_overall >= req_pte
            comparisons.append({
                'label': 'PTE Academic Overall',
                'required': str(req_pte),
                'student': str(profile.pte_overall),
                'met': met,
            })
            if met:
                if course.min_pte_band_notes:
                    band_pending_pass = True
                    reasons.append(
                        f'Your PTE Academic overall score {profile.pte_overall} meets {req_pte}, '
                        'but component minimums apply and individual component scores are not verified in your profile.'
                    )
                else:
                    confirmed_pass = True
                    reasons.append(
                        f'Your PTE Academic score {profile.pte_overall} meets the minimum requirement ({req_pte}).'
                    )
            else:
                failed_checks.append(
                    f'Your PTE Academic score {profile.pte_overall} is below the minimum requirement ({req_pte}).'
                )
        else:
            unverified_course_checks.append(
                f'Your PTE Academic score ({profile.pte_overall}) was provided, but no verified PTE requirement is published for this course.'
            )

    if confirmed_pass:
        reasons.extend(failed_checks)
        reasons.extend(unverified_course_checks)
        return STATUS_ELIGIBLE, reasons, comparisons, True

    if band_pending_pass:
        reasons.extend(failed_checks)
        reasons.extend(unverified_course_checks)
        return STATUS_POTENTIALLY_ELIGIBLE, reasons, comparisons, True

    if failed_checks and not unverified_course_checks:
        return STATUS_NOT_ELIGIBLE, failed_checks, comparisons, True

    if not has_any_english_req:
        return STATUS_INSUFFICIENT_INFO, unverified_course_checks, comparisons, False

    return STATUS_POTENTIALLY_ELIGIBLE, failed_checks + unverified_course_checks, comparisons, has_any_english_req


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


def evaluate_course_eligibility(profile, course, scholarships=None, academic_requirements=None):
    """
    Evaluate preliminary course eligibility with clear outcomes:
    Strong Academic Match, Related Subject Match, Potential Match — Additional Requirements,
    Academic Match — Subject Not Provided, Requirements Need Verification,
    or Does Not Currently Meet Published Requirements / Requirement Not Met.
    """
    acad_reqs = (
        academic_requirements
        if academic_requirements is not None
        else getattr(course, 'prefetched_academic_requirements', None)
    )
    if acad_reqs is None:
        acad_reqs = list(course.academic_requirements.all())

    academic_status, academic_reasons, academic_comparisons, has_academic_req = _evaluate_academic(
        profile, course
    )
    english_status, english_reasons, english_comparisons, has_english_req = _evaluate_english(
        profile, course
    )
    scholarship_status, scholarship_note, scholarship_items = _evaluate_scholarships(
        profile, course, scholarships=scholarships
    )
    subject_match = evaluate_subject_match(profile, course, academic_requirements=acad_reqs)

    has_bachelor = _has_bachelor_background(profile)
    priority_level = Course.DEGREE_MASTERS if has_bachelor else Course.DEGREE_BACHELORS
    is_priority_degree = course.degree_level == priority_level

    subject_unmet = subject_match['applies'] and subject_match['subject_status'] == 'unmet'
    subject_score = subject_match.get('score', 0)

    if academic_status == STATUS_NOT_ELIGIBLE or english_status == STATUS_NOT_ELIGIBLE or subject_unmet:
        overall_status = STATUS_NOT_ELIGIBLE
        if subject_unmet:
            match_status = 'subject_not_met'
            status_label = 'Subject Requirement Not Met'
        elif academic_status == STATUS_NOT_ELIGIBLE:
            match_status = 'academic_not_met'
            status_label = 'Academic Requirement Not Met'
        else:
            match_status = 'english_not_met'
            status_label = 'English Requirement Not Met'
    elif academic_status == STATUS_ELIGIBLE and english_status == STATUS_ELIGIBLE:
        if subject_match['applies']:
            cat = subject_match['category']
            if cat == MATCH_STRONG:
                overall_status = STATUS_ELIGIBLE
                match_status = MATCH_STRONG
                status_label = MATCH_CATEGORY_LABELS[MATCH_STRONG]
            elif cat == MATCH_RELATED:
                overall_status = STATUS_ELIGIBLE
                match_status = MATCH_RELATED
                status_label = MATCH_CATEGORY_LABELS[MATCH_RELATED]
            elif cat == MATCH_SUBJECT_NOT_PROVIDED:
                overall_status = STATUS_ELIGIBLE
                match_status = MATCH_SUBJECT_NOT_PROVIDED
                status_label = MATCH_CATEGORY_LABELS[MATCH_SUBJECT_NOT_PROVIDED]
            elif cat == MATCH_POTENTIAL_ADDITIONAL:
                overall_status = STATUS_POTENTIALLY_ELIGIBLE
                match_status = MATCH_POTENTIAL_ADDITIONAL
                status_label = MATCH_CATEGORY_LABELS[MATCH_POTENTIAL_ADDITIONAL]
            else:
                overall_status = STATUS_POTENTIALLY_ELIGIBLE
                match_status = MATCH_NEEDS_VERIFICATION
                status_label = MATCH_CATEGORY_LABELS[MATCH_NEEDS_VERIFICATION]
        else:
            overall_status = STATUS_ELIGIBLE
            match_status = 'profile_match'
            status_label = 'Profile Match'
    elif not has_academic_req and not has_english_req:
        if subject_match['applies'] and subject_match['category'] in (
            MATCH_STRONG,
            MATCH_RELATED,
            MATCH_POTENTIAL_ADDITIONAL,
        ):
            overall_status = STATUS_POTENTIALLY_ELIGIBLE
            match_status = subject_match['category']
            status_label = (
                MATCH_CATEGORY_LABELS[subject_match['category']]
                if subject_match['category'] == MATCH_POTENTIAL_ADDITIONAL
                else f"{subject_match['category_label']} (Conditional)"
            )
        elif subject_match['applies'] and subject_match['category'] == MATCH_NEEDS_VERIFICATION:
            overall_status = STATUS_INSUFFICIENT_INFO
            match_status = MATCH_NEEDS_VERIFICATION
            status_label = MATCH_CATEGORY_LABELS[MATCH_NEEDS_VERIFICATION]
        else:
            overall_status = STATUS_INSUFFICIENT_INFO
            match_status = 'insufficient_information'
            status_label = 'Insufficient Information'
    else:
        overall_status = STATUS_POTENTIALLY_ELIGIBLE
        if subject_match['applies'] and subject_match['category'] == MATCH_POTENTIAL_ADDITIONAL:
            match_status = MATCH_POTENTIAL_ADDITIONAL
            status_label = MATCH_CATEGORY_LABELS[MATCH_POTENTIAL_ADDITIONAL]
        elif subject_match['applies'] and subject_match['category'] == MATCH_NEEDS_VERIFICATION:
            match_status = MATCH_NEEDS_VERIFICATION
            status_label = MATCH_CATEGORY_LABELS[MATCH_NEEDS_VERIFICATION]
        else:
            match_status = 'conditional_match'
            status_label = 'Conditional Match'

    subject_reasons = list(subject_match.get('explanation') or []) if subject_match['applies'] else []
    reasons = subject_reasons + list(academic_reasons) + list(english_reasons)
    if course.moi_policy in (Course.MOI_ACCEPTED, Course.MOI_CONDITIONAL) and (
        profile is None or not profile.has_english_test
    ):
        moi_note = f' ({course.moi_notes})' if course.moi_notes else ''
        reasons.append(
            f'Official MOI policy: {course.get_moi_policy_display()}{moi_note}. '
            'Confirm whether your Bangladeshi institution meets all published MOI conditions.'
        )
    if course.subject_prerequisites or course.additional_requirements:
        if overall_status == STATUS_ELIGIBLE:
            reasons.append(
                'Please verify additional course-specific prerequisites directly with the university.'
            )

    if overall_status == STATUS_ELIGIBLE:
        if subject_match['applies'] and subject_match['explanation']:
            summary = subject_match['explanation'][0]
        else:
            summary = 'Your provided profile matches the verified published requirements used in this assessment.'
    elif overall_status == STATUS_INSUFFICIENT_INFO:
        summary = (
            'Available official requirements are currently insufficient for a reliable eligibility assessment. '
            'Please check the official university website.'
        )
    elif overall_status == STATUS_POTENTIALLY_ELIGIBLE:
        if profile is not None and not profile.has_english_test:
            summary = (
                f"{subject_match['explanation'][0]} {NO_ENGLISH_NOTICE}"
                if subject_match['applies'] and subject_match['explanation']
                else NO_ENGLISH_NOTICE
            )
        elif subject_match['applies'] and subject_match['explanation']:
            summary = subject_match['explanation'][0]
        else:
            summary = (
                'Your academic results appear aligned, but English proficiency, individual band scores, '
                'or qualification criteria require verification.'
            )
    else:
        if subject_unmet and subject_match['explanation']:
            summary = subject_match['explanation'][0]
        else:
            summary = 'Your current profile does not meet one or more verified published minimum requirements for this program.'

    subject_comparisons = []
    if subject_match['applies'] and subject_match.get('student_subject_raw'):
        accepted_disp = (
            ', '.join(subject_match.get('accepted_subjects') or [])
            or ('Any discipline' if subject_match.get('any_discipline') else 'See official entry requirements')
        )
        subject_comparisons.append({
            'label': "Bachelor's Subject / Major",
            'required': accepted_disp,
            'student': subject_match.get('student_subject_normalized') or subject_match.get('student_subject_raw'),
            'met': subject_match['subject_status'] in ('met', 'conditional'),
        })

    all_comparisons = subject_comparisons + academic_comparisons + english_comparisons
    matched_reqs = [c['label'] for c in all_comparisons if c.get('met')]
    unmet_reqs = [c['label'] for c in all_comparisons if not c.get('met')]
    missing_reqs = []
    if profile is not None and not profile.has_english_test:
        missing_reqs.append('English proficiency score (IELTS or PTE)')
    if not has_academic_req:
        missing_reqs.append('Verified Bangladesh-equivalent academic threshold')
    if subject_match['applies'] and subject_match.get('category') == MATCH_SUBJECT_NOT_PROVIDED:
        missing_reqs.append("Bachelor's Subject / Major (optional)")

    return {
        'course_id': course.pk,
        'overall_status': overall_status,
        'match_status': match_status,
        'status_label': status_label,
        'academic_status': academic_status,
        'academic_status_label': STATUS_LABELS[academic_status],
        'english_status': english_status,
        'english_status_label': STATUS_LABELS[english_status],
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
        'summary': summary,
        'reasons': reasons,
        'comparisons': all_comparisons,
        'is_priority_degree': is_priority_degree,
        'disclaimer': ADMISSION_DISCLAIMER,
    }


def evaluate_university_recommendation(profile, university, courses, scholarships=None):
    """Evaluate overall recommendation status and subject-aware sorting key for a university."""
    has_bachelor = _has_bachelor_background(profile)
    priority_level = Course.DEGREE_MASTERS if has_bachelor else Course.DEGREE_BACHELORS

    course_evals = []
    for course in courses:
        course_scholarships = [
            s for s in (scholarships or []) if s.course_id in (None, course.pk)
        ]
        ev = evaluate_course_eligibility(profile, course, scholarships=course_scholarships)
        course_evals.append((course, ev))

    priority_evals = [item for item in course_evals if item[0].degree_level == priority_level]
    relevant_pool = priority_evals if priority_evals else course_evals

    eligible_count = sum(1 for _, ev in relevant_pool if ev['overall_status'] == STATUS_ELIGIBLE)
    potential_count = sum(1 for _, ev in relevant_pool if ev['overall_status'] == STATUS_POTENTIALLY_ELIGIBLE)
    insufficient_count = sum(1 for _, ev in relevant_pool if ev['overall_status'] == STATUS_INSUFFICIENT_INFO)
    best_subject_score = max((ev.get('subject_score', 0) for _, ev in relevant_pool), default=0)
    strong_or_related_count = sum(
        1 for _, ev in relevant_pool
        if ev.get('subject_category') in (MATCH_STRONG, MATCH_RELATED)
    )

    if eligible_count > 0:
        uni_status = STATUS_ELIGIBLE
    elif potential_count > 0:
        uni_status = STATUS_POTENTIALLY_ELIGIBLE
    elif insufficient_count > 0 or not relevant_pool:
        uni_status = STATUS_INSUFFICIENT_INFO
    else:
        uni_status = STATUS_NOT_ELIGIBLE

    rank_tuple = (
        0 if priority_evals else 1,
        STATUS_PRIORITY[uni_status],
        -best_subject_score,
        -strong_or_related_count,
        -eligible_count,
        -potential_count,
        university.qs_ranking if university.qs_ranking is not None else 999999,
        university.name.lower(),
    )

    return {
        'university_id': university.slug,
        'overall_status': uni_status,
        'match_status': (
            'profile_match'
            if uni_status == STATUS_ELIGIBLE
            else 'conditional_match'
            if uni_status == STATUS_POTENTIALLY_ELIGIBLE
            else 'insufficient_information'
            if uni_status == STATUS_INSUFFICIENT_INFO
            else 'requirement_not_met'
        ),
        'status_label': STATUS_LABELS[uni_status],
        'priority_courses_count': len(priority_evals),
        'matching_courses_count': eligible_count + potential_count,
        'total_courses_count': len(course_evals),
        'eligible_count': eligible_count,
        'potentially_eligible_count': potential_count,
        'best_subject_score': best_subject_score,
        'strong_or_related_count': strong_or_related_count,
        'sort_key': rank_tuple,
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
    def match_university(profile, university, courses, scholarships=None):
        return evaluate_university_recommendation(
            profile,
            university,
            courses,
            scholarships=scholarships,
        )

    @staticmethod
    def match_course(profile, course, scholarships=None):
        return evaluate_course_eligibility(
            profile,
            course,
            scholarships=scholarships,
        )
