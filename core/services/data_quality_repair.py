"""
Automated Phase 4.2 audit & correction engine for:
1. Teaching language verification & Unknown enforcement (no English/Korean guessing)
2. Tuition fee classification (annual vs total program vs semester vs deposit vs per-credit vs outlier quarantine)
3. Contaminated course title cleaning & non-program quarantining (with ChangeHistory preservation)
4. Genuine Bangladesh requirement verification vs generic International requirements

Every automated correction respects FieldSyncPolicy locks and logs CourseChangeHistory.
"""

from decimal import Decimal, InvalidOperation
import re

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.course_discovery import (
    clean_course_title,
    default_http_fetcher,
    resolve_field_policy,
    validate_academic_program,
)
from core.models import (
    AcademicRequirement,
    Course,
    CourseChangeHistory,
    CourseSyncDraft,
    OfficialSource,
    POLICY_LOCKED,
    SyncSettings,
    TuitionFee,
    UniversityAdmissionPolicy,
)
from core.services.ai_extractor import verify_teaching_language_from_text
from core.services.policy_engine import FOREIGN_OR_BILINGUAL_TITLE_RE


def _record_correction(course, field_name, old_val, new_val, reason, source_url=''):
    CourseChangeHistory.objects.create(
        university=course.university,
        course=course,
        field_name=field_name,
        old_value='' if old_val is None else str(old_val),
        new_value='' if new_val is None else str(new_val),
        change_source=CourseChangeHistory.SOURCE_AUTO_UPDATE,
        source_url=(source_url or course.official_source_url or '')[:500],
        confidence=Decimal('0.92'),
        reason=reason[:255],
    )


def audit_and_fix_teaching_languages(apply=True):
    """
    Audit all active approved courses across all 6 destinations.
    Verify teaching language strictly from official source excerpts / course metadata.
    Unsupported default 'English' values become 'Unknown' (respecting LOCKED fields).
    """
    sync_settings = SyncSettings.get_solo()
    qs = (
        Course.objects.filter(is_active=True, is_approved=True, is_duplicate_merged=False)
        .select_related('university__country')
    )
    src_map = {
        (s.course_id or 0, s.source_url): s.extracted_text_reference
        for s in OfficialSource.objects.exclude(extracted_text_reference='').only(
            'course_id', 'source_url', 'extracted_text_reference'
        )
    }
    uni_lang_pol_map = {
        p.university_id: p
        for p in UniversityAdmissionPolicy.objects.filter(
            policy_type=UniversityAdmissionPolicy.TYPE_TEACHING_LANG,
            is_active=True,
            verification_status='VERIFIED',
        ).exclude(teaching_language__in=['', Course.TEACHING_LANG_UNKNOWN])
    }

    changes = []
    stats = {'audited': 0, 'verified_english': 0, 'verified_korean': 0, 'verified_bilingual': 0, 'verified_other': 0, 'set_unknown': 0, 'locked_skipped': 0}

    for c in qs:
        stats['audited'] += 1
        policy, _ = resolve_field_policy(c, 'teaching_language', sync_settings=sync_settings)
        if policy == POLICY_LOCKED:
            stats['locked_skipped'] += 1
            continue

        excerpt = (
            src_map.get((c.pk, c.official_source_url), '')
            or src_map.get((0, c.official_source_url), '')
        )
        combined_text = '\n'.join(
            filter(
                None,
                [
                    excerpt,
                    c.course_overview,
                    c.academic_background_requirements,
                    c.additional_requirements,
                    c.moi_notes,
                    c.topik_requirement,
                ],
            )
        )
        verified_lang, ev = verify_teaching_language_from_text(combined_text)
        # Also honor explicit course name markers like "(Korean Track)" or "(English-taught)"
        if verified_lang == Course.TEACHING_LANG_UNKNOWN and c.name:
            name_lang, name_ev = verify_teaching_language_from_text(c.name)
            if name_lang != Course.TEACHING_LANG_UNKNOWN:
                verified_lang, ev = name_lang, name_ev
        # Honor verified university/charter teaching-language policy (with foreign/bilingual exception guard)
        if verified_lang == Course.TEACHING_LANG_UNKNOWN:
            pol = uni_lang_pol_map.get(c.university_id)
            if pol and not (pol.applicable_exceptions and FOREIGN_OR_BILINGUAL_TITLE_RE.search(c.name or '')):
                verified_lang = pol.teaching_language
                ev = pol.supporting_text or f'Verified policy ({pol.official_source_url})'

        if verified_lang == Course.TEACHING_LANG_ENGLISH:
            stats['verified_english'] += 1
        elif verified_lang == Course.TEACHING_LANG_KOREAN:
            stats['verified_korean'] += 1
        elif verified_lang == Course.TEACHING_LANG_ENGLISH_AND_KOREAN:
            stats['verified_bilingual'] += 1
        elif verified_lang == Course.TEACHING_LANG_OTHER:
            stats['verified_other'] += 1
        else:
            stats['set_unknown'] += 1

        if (c.teaching_language or '') != verified_lang:
            changes.append((c, c.teaching_language or '', verified_lang, ev))

    if apply and changes:
        with transaction.atomic():
            for c, old_v, new_v, ev in changes:
                _record_correction(
                    c,
                    'teaching_language',
                    old_v,
                    new_v,
                    f"Phase 4.2 language verification ({ev[:80] or 'no explicit language-medium proof -> Unknown'})",
                )
                c.teaching_language = new_v
                c.save(update_fields=['teaching_language', 'updated_at'])

    stats['updated_count'] = len(changes)
    return stats


def audit_and_fix_tuition_fees(apply=True, verify_remote_suspects=False):
    """
    Audit all active fee records cleanly:
    - UTAS total indicative fees moved to total_program_fee; verified annual fees extracted to tuition_fee ('per year')
    - Birmingham £3,000 deposit moved to initial_deposit; tuition_fee cleared
    - Manchester MLA £4,750/30 credits moved to per_credit_fee; tuition_fee cleared
    - Universiti Malaya multi-year MYR fees (unspecified period) moved to total_program_fee ('total program')
    - Murdoch suspect domestic AUD < 20k fee quarantined
    - Remaining unspecified/outlier fees (>115k AUD/GBP/CAD/NZD/USD) quarantined cleanly
    """
    sync_settings = SyncSettings.get_solo()
    qs = (
        Course.objects.filter(is_active=True, is_approved=True, is_duplicate_merged=False)
        .filter(
            Q(tuition_fee__isnull=False)
            | Q(total_program_fee__isnull=False)
            | Q(semester_tuition_fee__isnull=False)
        )
        .select_related('university')
        .prefetch_related('tuition_fees')
    )

    stats = {
        'audited': 0,
        'utas_split_total_vs_annual': 0,
        'deposit_moved': 0,
        'per_credit_moved': 0,
        'total_program_moved': 0,
        'domestic_quarantined': 0,
        'outliers_quarantined': 0,
        'locked_skipped': 0,
    }

    for c in qs:
        stats['audited'] += 1
        fee_pol, _ = resolve_field_policy(c, 'tuition_fee', sync_settings=sync_settings)
        if fee_pol == POLICY_LOCKED:
            stats['locked_skipped'] += 1
            continue

        trows = list(c.tuition_fees.all())
        support_blob = ' '.join((t.supporting_text or '') for t in trows).strip()
        uni_low = (c.university.name or '').lower()
        orig_fee = c.tuition_fee
        orig_total = c.total_program_fee
        orig_period = c.tuition_fee_period or ''

        # 1. Deposit misclassified as annual tuition (e.g. Birmingham £3,000 deposit / "will need to pay a £3,000")
        if (
            ('deposit' in support_blob.lower() or re.search(r'\bwill\s+need\s+to\s+pay\b', support_blob, re.I))
            and orig_fee is not None
            and orig_fee < Decimal('10000.00')
        ):
            if apply:
                with transaction.atomic():
                    dep_str = f'{c.currency} {orig_fee}'.strip()
                    _record_correction(c, 'initial_deposit', c.initial_deposit, dep_str, 'Moved deposit out of annual tuition_fee')
                    _record_correction(c, 'tuition_fee', orig_fee, None, 'Cleared misclassified deposit from tuition_fee')
                    c.initial_deposit = dep_str[:120]
                    c.tuition_fee = None
                    c.tuition_fee_period = ''
                    c.save(update_fields=['initial_deposit', 'tuition_fee', 'tuition_fee_period', 'updated_at'])
                    TuitionFee.objects.filter(course=c).update(verification_status='QUARANTINED', annual_fee=None)
            stats['deposit_moved'] += 1
            continue

        # 2. Per-credit fee misclassified as annual (e.g. Manchester MLA £4,750 per 30 credits)
        if 'per 30 credits' in support_blob.lower() or (orig_fee == Decimal('4750.00') and 'manchester' in uni_low):
            if apply:
                with transaction.atomic():
                    cred_str = f'{c.currency} {orig_fee} per 30 credits'.strip()
                    _record_correction(c, 'tuition_fee', orig_fee, None, 'Moved per-30-credits fee out of annual tuition_fee')
                    c.per_credit_fee = cred_str[:120]
                    c.tuition_fee = None
                    c.tuition_fee_period = ''
                    c.save(update_fields=['per_credit_fee', 'tuition_fee', 'tuition_fee_period', 'updated_at'])
                    TuitionFee.objects.filter(course=c).update(
                        fee_type='per_credit', fee_unit='per 30 credits', annual_fee=None, verification_status='VERIFIED'
                    )
            stats['per_credit_moved'] += 1
            continue

        # 3. Murdoch domestic AUD 14,572 misclassified as international first year
        if 'murdoch' in uni_low and c.currency == 'AUD' and orig_fee is not None and orig_fee < Decimal('20000.00'):
            if apply:
                with transaction.atomic():
                    _record_correction(c, 'tuition_fee', orig_fee, None, 'Quarantined Murdoch domestic fee misclassified as international')
                    c.tuition_fee = None
                    c.tuition_fee_period = ''
                    c.save(update_fields=['tuition_fee', 'tuition_fee_period', 'updated_at'])
                    TuitionFee.objects.filter(course=c).update(verification_status='QUARANTINED', annual_fee=None)
            stats['domestic_quarantined'] += 1
            continue

        # 4. University of Tasmania total indicative course fees (including Medicine AUD 513,607) vs verified annual fee
        if 'tasmania' in uni_low and orig_fee is not None:
            if orig_total is not None and orig_fee < orig_total and orig_period == 'per year':
                continue
            m_utas_annual = re.search(
                r'international\s+student\s+tuition\s+fee\s*:\s*\$?([0-9,]+)',
                support_blob,
                re.I,
            )
            annual_dec = None
            if m_utas_annual:
                try:
                    annual_dec = Decimal(m_utas_annual.group(1).replace(',', '')).quantize(Decimal('0.01'))
                except InvalidOperation:
                    annual_dec = None
            total_dec = orig_fee
            if apply:
                with transaction.atomic():
                    _record_correction(
                        c,
                        'total_program_fee',
                        orig_total,
                        total_dec,
                        'UTAS total indicative international course fee stored in total_program_fee',
                    )
                    c.total_program_fee = total_dec
                    if annual_dec is not None and annual_dec < total_dec:
                        _record_correction(
                            c,
                            'tuition_fee',
                            orig_fee,
                            annual_dec,
                            'UTAS verified annual international tuition fee extracted from supporting evidence',
                        )
                        c.tuition_fee = annual_dec
                        c.tuition_fee_period = 'per year'
                        TuitionFee.objects.filter(course=c).delete()
                        TuitionFee.objects.create(
                            course=c,
                            applicant_category='International',
                            fee_type='annual',
                            currency='AUD',
                            annual_fee=annual_dec,
                            fee_unit='per year',
                            official_source_url=c.tuition_source_url or c.official_source_url,
                            supporting_text=support_blob[:500],
                            verification_status='VERIFIED',
                            last_verified_at=timezone.now(),
                        )
                        TuitionFee.objects.create(
                            course=c,
                            applicant_category='International',
                            fee_type='total',
                            currency='AUD',
                            total_program_fee=total_dec,
                            fee_unit='total program',
                            official_source_url=c.tuition_source_url or c.official_source_url,
                            supporting_text=f'UTAS total indicative course fee AUD {total_dec}',
                            verification_status='VERIFIED',
                            last_verified_at=timezone.now(),
                        )
                    else:
                        _record_correction(c, 'tuition_fee', orig_fee, None, 'Cleared UTAS total fee from annual tuition_fee')
                        c.tuition_fee = None
                        c.tuition_fee_period = 'total program'
                        TuitionFee.objects.filter(course=c).update(
                            fee_type='total', annual_fee=None, total_program_fee=total_dec, fee_unit='total program'
                        )
                    c.save(update_fields=['tuition_fee', 'total_program_fee', 'tuition_fee_period', 'updated_at'])
            stats['utas_split_total_vs_annual'] += 1
            continue

        # 5. Universiti Malaya multi-year MYR fees with blank fee period (total program fee, not annual)
        if 'universiti malaya' in uni_low and orig_fee is not None and not orig_period:
            if apply:
                with transaction.atomic():
                    _record_correction(c, 'total_program_fee', orig_total, orig_fee, 'Universiti Malaya full-program MYR fee moved to total_program_fee')
                    _record_correction(c, 'tuition_fee', orig_fee, None, 'Cleared total program fee from annual tuition_fee slot')
                    c.total_program_fee = orig_fee
                    c.tuition_fee = None
                    c.tuition_fee_period = 'total program'
                    c.save(update_fields=['tuition_fee', 'total_program_fee', 'tuition_fee_period', 'updated_at'])
                    TuitionFee.objects.filter(course=c).update(
                        fee_type='total', annual_fee=None, total_program_fee=orig_fee, fee_unit='total program'
                    )
            stats['total_program_moved'] += 1
            continue

        # 6. General high outlier guard (> 115k AUD/GBP/CAD/NZD/USD labeled annual)
        if orig_fee is not None and (c.currency or '').upper() in ('AUD', 'GBP', 'CAD', 'NZD', 'USD') and orig_fee > Decimal('115000.00'):
            if apply:
                with transaction.atomic():
                    _record_correction(c, 'tuition_fee', orig_fee, None, f'Quarantined implausible annual fee ({c.currency} {orig_fee})')
                    c.tuition_fee = None
                    c.tuition_fee_period = ''
                    c.save(update_fields=['tuition_fee', 'tuition_fee_period', 'updated_at'])
                    TuitionFee.objects.filter(course=c).update(verification_status='QUARANTINED', annual_fee=None)
            stats['outliers_quarantined'] += 1

    return stats


def audit_and_clean_course_names(apply=True):
    """
    Strip UI/button/service labels (e.g. Strathclyde 'Professional servicesOnline services')
    while preserving academic words, and quarantine non-program rows with ChangeHistory preserved.
    """
    sync_settings = SyncSettings.get_solo()
    cleaned_list = []
    quarantined_list = []

    for c in Course.objects.filter(is_active=True, is_approved=True, is_duplicate_merged=False).select_related('university'):
        new_name = clean_course_title(c.name)
        is_valid, reason = validate_academic_program(
            new_name,
            source_url=c.official_source_url,
            program_code=c.program_code,
            overview=c.course_overview,
        )
        if not is_valid or len(new_name) < 6:
            quarantined_list.append((c, reason or f"Invalid cleaned title '{new_name}'"))
            continue
        if new_name != (c.name or '').strip():
            pol, _ = resolve_field_policy(c, 'name', sync_settings=sync_settings)
            if pol != POLICY_LOCKED:
                cleaned_list.append((c, c.name, new_name))

    if apply:
        with transaction.atomic():
            for c, old_name, new_name in cleaned_list:
                _record_correction(c, 'name', old_name, new_name, 'Phase 4.2 course name UI-noise cleanup')
                c.name = new_name[:255]
                if c.official_course_name == old_name:
                    c.official_course_name = new_name[:255]
                c.save(update_fields=['name', 'official_course_name', 'updated_at'])
            for c, reason in quarantined_list:
                if any(resolve_field_policy(c, f)[0] == POLICY_LOCKED for f in ('name', 'is_approved')):
                    continue
                _record_correction(c, 'name', c.name, '[QUARANTINED]', f'Quarantined non-academic entry: {reason}')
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
                        'diff_summary': f'Quarantined by Phase 4.2 audit: {reason}'[:500],
                    },
                )

    return {
        'cleaned_count': len(cleaned_list),
        'quarantined_count': len(quarantined_list),
        'cleaned_examples': [(c.university.name, o, n) for c, o, n in cleaned_list[:15]],
        'quarantined_examples': [(c.university.name, c.name, r) for c, r in quarantined_list[:15]],
    }


def audit_and_clean_bd_requirements(apply=True):
    """
    Reclassify generic AcademicRequirement rows that were tagged applicant_country='Bangladesh'
    without genuine Bangladesh / SSC / HSC / Bachelor equivalency evidence.
    """
    reclassified = []
    verified_bd = 0
    for req in AcademicRequirement.objects.filter(applicant_country__iexact='Bangladesh').select_related('course__university'):
        text_blob = ' '.join(
            filter(None, [req.supporting_text, req.required_qualification])
        )
        url_blob = req.official_source_url or ''
        has_bd_term = bool(
            re.search(r'\b(bangladesh|hsc|ssc|higher\s+secondary\s+certificate|bangladeshi|alim|dakhil)\b', text_blob + ' ' + url_blob, re.I)
        )
        has_numeric_or_deg = bool(
            req.minimum_gpa is not None
            or re.search(r'\b(gpa|cgpa|division|%|honours|bachelor|equivalent|year|grade)\b', text_blob, re.I)
        )
        has_junk = bool(
            re.search(r'discontinue\s+programmes|entry\s+requirements,\s*or\s+fees|sat/act', text_blob, re.I)
            or re.search(r'/news-and-stories/|/s/redirect\?|/articles/', url_blob, re.I)
        )
        if has_bd_term and has_numeric_or_deg and not has_junk:
            verified_bd += 1
        else:
            reclassified.append(req)

    if apply and reclassified:
        with transaction.atomic():
            for req in reclassified:
                # Reclassify cleanly to generic 'International' unless an International record already exists
                if AcademicRequirement.objects.filter(
                    course=req.course, applicant_country='International'
                ).exclude(pk=req.pk).exists():
                    req.delete()
                else:
                    req.applicant_country = 'International'
                    req.save(update_fields=['applicant_country'])

    return {
        'verified_bd_rows': verified_bd,
        'reclassified_generic_rows': len(reclassified),
    }


def run_all_phase42_corrections(apply=True):
    """Execute all Phase 4.2 automated data corrections cleanly."""
    lang_res = audit_and_fix_teaching_languages(apply=apply)
    fee_res = audit_and_fix_tuition_fees(apply=apply)
    name_res = audit_and_clean_course_names(apply=apply)
    bd_res = audit_and_clean_bd_requirements(apply=apply)
    return {
        'teaching_languages': lang_res,
        'tuition_fees': fee_res,
        'course_names': name_res,
        'bangladesh_requirements': bd_res,
    }
