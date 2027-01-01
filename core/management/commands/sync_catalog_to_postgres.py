"""Non-destructive idempotent bulk catalog sync from local SQLite snapshot to PostgreSQL."""

import json
import sqlite3
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, models, transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from core.models import (
    AcademicRequirement,
    Campus,
    Country,
    CountryDiscoveryCoverage,
    Course,
    CourseIntake,
    EnglishRequirement,
    FieldProvenance,
    FieldSyncPolicy,
    MoiPolicy,
    POLICY_LOCKED,
    Scholarship,
    SubjectTaxonomy,
    SyncSettings,
    TuitionFee,
    University,
    UniversityAdmissionPolicy,
    UniversityAlias,
    UniversityRanking,
)


def _coerce_row_value(field, val):
    if val is None:
        return None
    if isinstance(field, models.BooleanField):
        return bool(val)
    if isinstance(field, models.DecimalField):
        try:
            return Decimal(str(val))
        except (InvalidOperation, ValueError, TypeError):
            return None
    if isinstance(field, models.DateTimeField) and isinstance(val, str):
        dt = parse_datetime(val.replace(' ', 'T'))
        if dt is not None and timezone.is_naive(dt):
            dt = timezone.make_aware(dt, timezone.get_current_timezone())
        return dt
    if isinstance(field, models.DateField) and not isinstance(field, models.DateTimeField) and isinstance(val, str):
        return parse_date(val[:10])
    if isinstance(field, models.JSONField) and isinstance(val, str):
        try:
            return json.loads(val or '[]')
        except Exception:
            return []
    return val


def _build_fast_lock_lookup(sync_settings):
    """Preload all FieldSyncPolicy rows in 1 query for O(1) per-field lock checks."""
    course_locks = {}
    uni_locks = {}
    global_locks = {}
    for fp in FieldSyncPolicy.objects.all():
        if fp.course_id:
            course_locks[(fp.course_id, fp.field_name)] = fp.policy
        elif fp.university_id:
            uni_locks[(fp.university_id, fp.field_name)] = fp.policy
        else:
            global_locks[fp.field_name] = fp.policy

    def is_locked(course_obj, field_name):
        pol = course_locks.get((course_obj.pk, field_name))
        if pol:
            return pol == POLICY_LOCKED
        if course_obj.sync_update_policy:
            return course_obj.sync_update_policy == POLICY_LOCKED
        pol = uni_locks.get((course_obj.university_id, field_name))
        if pol:
            return pol == POLICY_LOCKED
        uni = course_obj.university
        if uni.sync_update_policy:
            return uni.sync_update_policy == POLICY_LOCKED
        if getattr(uni, 'country_id', None) and getattr(uni.country, 'sync_update_policy', ''):
            return uni.country.sync_update_policy == POLICY_LOCKED
        pol = global_locks.get(field_name)
        if pol:
            return pol == POLICY_LOCKED
        return sync_settings.default_update_policy == POLICY_LOCKED

    return is_locked


class Command(BaseCommand):
    help = (
        'Safely bulk-upsert verified catalog tables from local SQLite into the configured '
        'PostgreSQL database without modifying student profiles, auth users, or locked fields.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--sqlite-path',
            type=str,
            default=str(Path(settings.BASE_DIR) / 'db.sqlite3'),
            help='Path to local SQLite database file.',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Run full sync inside a rolled-back transaction without persisting changes.',
        )
        parser.add_argument(
            '--rehearsal',
            action='store_true',
            help='Allow running against a non-Postgres isolated rehearsal DB for migration testing.',
        )

    def handle(self, *args, **options):
        if connection.vendor != 'postgresql' and not options['rehearsal']:
            raise CommandError(
                f'Active default database is {connection.vendor}; point DATABASE_URL to PostgreSQL before running.'
            )

        sqlite_path = Path(options['sqlite_path'])
        if not sqlite_path.exists():
            raise CommandError(f'SQLite file not found: {sqlite_path}')

        src = sqlite3.connect(str(sqlite_path))
        src.row_factory = sqlite3.Row

        def fetch_rows(table):
            return [dict(r) for r in src.execute(f'SELECT * FROM {table}').fetchall()]

        self.stdout.write(
            f'Bulk-syncing catalog {sqlite_path} -> {connection.vendor} ({connection.settings_dict.get("NAME")})...'
        )

        with transaction.atomic():
            # 0. Remove obsolete 0003 demo placeholders ONLY when not present in SQLite source
            src_uni_rows = fetch_rows('core_university')
            src_uni_slugs = {r['slug'] for r in src_uni_rows}
            Course.objects.filter(
                is_demo=True, is_verified=False, eligibility_results__isnull=True
            ).exclude(university__slug__in=src_uni_slugs).delete()
            University.objects.filter(
                is_demo=True, courses__isnull=True
            ).exclude(slug__in=src_uni_slugs).delete()

            # 1. Countries
            country_id_map = {}
            existing_countries = {c.slug: c for c in Country.objects.all()}
            for r in fetch_rows('core_country'):
                defaults = {
                    'name': r['name'],
                    'display_name': r['display_name'],
                    'flag_emoji': r['flag_emoji'],
                    'display_order': r['display_order'],
                    'sync_update_policy': r.get('sync_update_policy', ''),
                    'is_active': bool(r['is_active']),
                }
                obj = existing_countries.get(r['slug'])
                if obj is None:
                    obj = Country.objects.create(slug=r['slug'], **defaults)
                else:
                    changed = False
                    for k, v in defaults.items():
                        if getattr(obj, k) != v:
                            setattr(obj, k, v)
                            changed = True
                    if changed:
                        obj.save()
                country_id_map[r['id']] = obj

            # 2. SubjectTaxonomy (only initialize if empty)
            if SubjectTaxonomy.objects.count() < 50:
                from core.services.subject_taxonomy import ensure_subject_taxonomy
                ensure_subject_taxonomy()

            # 3. Universities (diff-checked bulk_create / bulk_update)
            uni_fields = [
                f for f in University._meta.fields
                if f.name not in ('id', 'country', 'created_at', 'updated_at')
            ]
            existing_unis = {u.slug: u for u in University.objects.all()}
            uni_id_map = {}
            u_create, u_create_src, u_update = [], [], []
            for r in src_uni_rows:
                c_obj = country_id_map.get(r['country_id'])
                if not c_obj:
                    continue
                vals = {'country': c_obj}
                for f in uni_fields:
                    if f.name in r:
                        vals[f.name] = _coerce_row_value(f, r[f.name])
                ex = existing_unis.get(r['slug'])
                if ex is None:
                    u_create.append(University(**vals))
                    u_create_src.append(r['id'])
                else:
                    changed = ex.country_id != c_obj.pk
                    for k, v in vals.items():
                        if k != 'country' and getattr(ex, k) != v:
                            setattr(ex, k, v)
                            changed = True
                    if changed:
                        ex.country = c_obj
                        u_update.append(ex)
                    uni_id_map[r['id']] = ex
            if u_create:
                created_u = University.objects.bulk_create(u_create, batch_size=500)
                for sid, obj in zip(u_create_src, created_u):
                    uni_id_map[sid] = obj
            if u_update:
                University.objects.bulk_update(
                    u_update,
                    ['country'] + [f.name for f in uni_fields],
                    batch_size=500,
                )
            self.stdout.write(f'  Synced {len(uni_id_map)} universities ({len(u_create)} created, {len(u_update)} updated).')

            # 4. CountryDiscoveryCoverage
            cov_fields = [
                f for f in CountryDiscoveryCoverage._meta.fields
                if f.name not in ('id', 'country')
            ]
            for r in fetch_rows('core_countrydiscoverycoverage'):
                c_obj = country_id_map.get(r['country_id'])
                if not c_obj:
                    continue
                defaults = {f.name: _coerce_row_value(f, r[f.name]) for f in cov_fields if f.name in r and r[f.name] is not None}
                CountryDiscoveryCoverage.objects.update_or_create(country=c_obj, defaults=defaults)

            # 5. UniversityAlias, Campus, UniversityRanking (bulk)
            existing_aliases = {(a.university_id, a.normalized_alias) for a in UniversityAlias.objects.all()}
            al_create = []
            for r in fetch_rows('core_universityalias'):
                u_obj = uni_id_map.get(r['university_id'])
                if u_obj and (u_obj.pk, r['normalized_alias']) not in existing_aliases:
                    existing_aliases.add((u_obj.pk, r['normalized_alias']))
                    al_create.append(
                        UniversityAlias(
                            university=u_obj,
                            alias_name=r['alias_name'],
                            normalized_alias=r['normalized_alias'],
                        )
                    )
            if al_create:
                UniversityAlias.objects.bulk_create(al_create, batch_size=500)

            existing_campuses = {(c.university_id, c.name) for c in Campus.objects.all()}
            camp_create = []
            for r in fetch_rows('core_campus'):
                u_obj = uni_id_map.get(r['university_id'])
                if u_obj and (u_obj.pk, r['name']) not in existing_campuses:
                    existing_campuses.add((u_obj.pk, r['name']))
                    camp_create.append(
                        Campus(
                            university=u_obj,
                            name=r['name'],
                            city=r.get('city', ''),
                            state_province=r.get('state_province', ''),
                            country_name=r.get('country_name', ''),
                            address=r.get('address', ''),
                            official_source_url=r.get('official_source_url', ''),
                            verification_status=r.get('verification_status', 'VERIFIED'),
                            is_main=bool(r.get('is_main')),
                        )
                    )
            if camp_create:
                Campus.objects.bulk_create(camp_create, batch_size=500)

            existing_ranks = {(rk.university_id, rk.ranking_provider, rk.ranking_edition): rk for rk in UniversityRanking.objects.all()}
            rk_create = []
            for r in fetch_rows('core_universityranking'):
                u_obj = uni_id_map.get(r['university_id'])
                if not u_obj:
                    continue
                key = (u_obj.pk, r['ranking_provider'], r['ranking_edition'])
                if key not in existing_ranks:
                    rk_create.append(
                        UniversityRanking(
                            university=u_obj,
                            ranking_provider=r['ranking_provider'],
                            ranking_type=r.get('ranking_type', 'world'),
                            ranking_edition=r['ranking_edition'],
                            world_rank=r['world_rank'],
                            rank_display_value=r.get('rank_display_value', ''),
                            official_ranking_url=r.get('official_ranking_url', ''),
                            ranking_status=r.get('ranking_status', ''),
                        )
                    )
            if rk_create:
                UniversityRanking.objects.bulk_create(rk_create, batch_size=500)

            # 6. Preload field locks in O(1) and sync Courses cleanly
            sync_cfg = SyncSettings.get_solo()
            is_field_locked = _build_fast_lock_lookup(sync_cfg)

            course_fields = [
                f for f in Course._meta.fields
                if f.name not in ('id', 'university', 'faculty', 'requirement_template', 'canonical_course', 'created_at', 'updated_at')
            ]
            by_code = {}
            by_name_nocode = {}
            by_name_any = {}
            for c_existing in Course.objects.select_related('university__country').all():
                code_l = (c_existing.program_code or '').strip().lower()
                name_l = (c_existing.name or '').strip().lower()
                if code_l:
                    by_code[(c_existing.university_id, c_existing.degree_level, code_l)] = c_existing
                else:
                    by_name_nocode[(c_existing.university_id, c_existing.degree_level, name_l)] = c_existing
                by_name_any.setdefault((c_existing.university_id, c_existing.degree_level, name_l), c_existing)

            src_course_rows = fetch_rows('core_course')
            course_id_map = {}
            seen_pg_ids = set()
            seen_create_nocode = set(by_name_nocode.keys())
            seen_create_code = set(by_code.keys())
            to_create, create_src_ids, to_update = [], [], []
            for r in src_course_rows:
                u_obj = uni_id_map.get(r['university_id'])
                if not u_obj:
                    continue
                vals = {}
                for f in course_fields:
                    if f.name in r:
                        vals[f.name] = _coerce_row_value(f, r[f.name])
                code_val = (r.get('program_code') or '').strip()
                code_l = code_val.lower()
                name_l = (r.get('name') or '').strip().lower()
                match = None
                if code_l:
                    cand = by_code.get((u_obj.pk, r['degree_level'], code_l))
                    if cand and cand.pk not in seen_pg_ids:
                        match = cand
                    else:
                        fallback_cand = by_name_nocode.get((u_obj.pk, r['degree_level'], name_l))
                        if fallback_cand and fallback_cand.pk not in seen_pg_ids:
                            match = fallback_cand
                else:
                    cand = by_name_nocode.get((u_obj.pk, r['degree_level'], name_l))
                    if cand and cand.pk not in seen_pg_ids:
                        match = cand

                if match is None:
                    if code_l:
                        ck = (u_obj.pk, r['degree_level'], code_l)
                        if ck in seen_create_code:
                            continue
                        seen_create_code.add(ck)
                    else:
                        nk = (u_obj.pk, r['degree_level'], name_l)
                        if nk in seen_create_nocode:
                            continue
                        seen_create_nocode.add(nk)
                    to_create.append(Course(university=u_obj, **vals))
                    create_src_ids.append(r['id'])
                else:
                    seen_pg_ids.add(match.pk)
                    changed = False
                    for col, v in vals.items():
                        if getattr(match, col) != v:
                            if is_field_locked(match, col):
                                continue
                            setattr(match, col, v)
                            changed = True
                    if changed:
                        to_update.append(match)
                    course_id_map[r['id']] = match

            if to_create:
                created_objs = Course.objects.bulk_create(to_create, batch_size=500)
                for src_cid, obj in zip(create_src_ids, created_objs):
                    course_id_map[src_cid] = obj
            if to_update:
                Course.objects.bulk_update(to_update, [f.name for f in course_fields], batch_size=500)

            # Second pass: preserve deduplication canonical_course links cleanly across PG IDs
            canon_updates = []
            for r in src_course_rows:
                src_canon_id = r.get('canonical_course_id')
                if not src_canon_id:
                    continue
                c_obj = course_id_map.get(r['id'])
                canon_obj = course_id_map.get(src_canon_id)
                if c_obj and canon_obj and c_obj.canonical_course_id != canon_obj.pk:
                    c_obj.canonical_course = canon_obj
                    canon_updates.append(c_obj)
            if canon_updates:
                Course.objects.bulk_update(canon_updates, ['canonical_course'], batch_size=500)

            self.stdout.write(f'  Synced courses: {len(to_create)} created, {len(to_update)} updated ({len(canon_updates)} canonical links).')

            # 7. Scholarships (bulk)
            existing_schols = {(s.university_id, s.course_id, s.name) for s in Scholarship.objects.all()}
            sc_create = []
            for r in fetch_rows('core_scholarship'):
                u_obj = uni_id_map.get(r['university_id'])
                if not u_obj:
                    continue
                c_obj = course_id_map.get(r.get('course_id')) if r.get('course_id') else None
                cid = c_obj.pk if c_obj else None
                if (u_obj.pk, cid, r['name']) not in existing_schols:
                    existing_schols.add((u_obj.pk, cid, r['name']))
                    sc_create.append(
                        Scholarship(
                            university=u_obj,
                            course=c_obj,
                            name=r['name'],
                            amount_or_percentage=r.get('amount_or_percentage', ''),
                            eligibility_criteria=r.get('eligibility_criteria', ''),
                            min_gpa_cgpa=r.get('min_gpa_cgpa'),
                            grading_scale=r.get('grading_scale', ''),
                            deadline=r.get('deadline', ''),
                            benefits=r.get('benefits', ''),
                            official_website=r.get('official_website', ''),
                            verification_status=r.get('verification_status', 'VERIFIED'),
                            is_active=bool(r.get('is_active', True)),
                        )
                    )
            if sc_create:
                Scholarship.objects.bulk_create(sc_create, batch_size=500)

            # 8. AcademicRequirement & FieldProvenance (diff-checked bulk)
            acad_existing = {(a.course_id, a.applicant_country): a for a in AcademicRequirement.objects.all()}
            acad_create, acad_update = [], []
            acad_cols = [
                'qualification_level', 'required_qualification', 'required_degree_subject',
                'accepted_subjects', 'accepted_disciplines', 'related_disciplines',
                'required_modules', 'minimum_gpa', 'maximum_gpa_scale',
                'prerequisite_requirements', 'work_experience_requirement', 'portfolio_requirement',
                'any_discipline', 'conversion_course', 'case_by_case',
                'additional_requirements', 'official_source_url', 'supporting_text',
                'rule_confidence', 'verification_status',
            ]
            for r in fetch_rows('core_academicrequirement'):
                c_obj = course_id_map.get(r['course_id'])
                if not c_obj:
                    continue
                acc_disc = _coerce_row_value(AcademicRequirement._meta.get_field('accepted_disciplines'), r.get('accepted_disciplines')) or []
                rel_disc = _coerce_row_value(AcademicRequirement._meta.get_field('related_disciplines'), r.get('related_disciplines')) or []
                fields = {
                    'qualification_level': r.get('qualification_level', ''),
                    'required_qualification': r.get('required_qualification', ''),
                    'required_degree_subject': r.get('required_degree_subject', ''),
                    'accepted_subjects': r.get('accepted_subjects', ''),
                    'accepted_disciplines': acc_disc,
                    'related_disciplines': rel_disc,
                    'required_modules': r.get('required_modules', ''),
                    'minimum_gpa': _coerce_row_value(AcademicRequirement._meta.get_field('minimum_gpa'), r.get('minimum_gpa')),
                    'maximum_gpa_scale': _coerce_row_value(AcademicRequirement._meta.get_field('maximum_gpa_scale'), r.get('maximum_gpa_scale')),
                    'prerequisite_requirements': r.get('prerequisite_requirements', ''),
                    'work_experience_requirement': r.get('work_experience_requirement', ''),
                    'portfolio_requirement': r.get('portfolio_requirement', ''),
                    'any_discipline': bool(r.get('any_discipline')),
                    'conversion_course': bool(r.get('conversion_course')),
                    'case_by_case': bool(r.get('case_by_case')),
                    'additional_requirements': r.get('additional_requirements', ''),
                    'official_source_url': r.get('official_source_url', ''),
                    'supporting_text': r.get('supporting_text', ''),
                    'rule_confidence': r.get('rule_confidence', 'verified'),
                    'verification_status': r.get('verification_status', 'VERIFIED'),
                }
                existing = acad_existing.get((c_obj.pk, r['applicant_country']))
                if existing is None:
                    acad_create.append(AcademicRequirement(course=c_obj, applicant_country=r['applicant_country'], **fields))
                else:
                    changed = False
                    for k, v in fields.items():
                        if getattr(existing, k) != v:
                            setattr(existing, k, v)
                            changed = True
                    if changed:
                        acad_update.append(existing)
            if acad_create:
                AcademicRequirement.objects.bulk_create(acad_create, batch_size=500)
            if acad_update:
                AcademicRequirement.objects.bulk_update(acad_update, acad_cols, batch_size=500)

            prov_existing = {(p.course_id, p.field_name) for p in FieldProvenance.objects.all()}
            prov_create = []
            for r in fetch_rows('core_fieldprovenance'):
                c_obj = course_id_map.get(r.get('course_id')) if r.get('course_id') else None
                u_obj = uni_id_map.get(r.get('university_id')) if r.get('university_id') else None
                cid = c_obj.pk if c_obj else None
                if (cid, r['field_name']) not in prov_existing:
                    prov_existing.add((cid, r['field_name']))
                    prov_create.append(
                        FieldProvenance(
                            course=c_obj,
                            university=u_obj,
                            field_name=r['field_name'],
                            source_url=r.get('source_url', ''),
                            source_section=r.get('source_section', ''),
                            extraction_method=r.get('extraction_method', 'structured_parser'),
                            confidence_score=r.get('confidence_score', 0.80),
                            evidence_excerpt=r.get('evidence_excerpt', ''),
                            verification_status=r.get('verification_status', 'VERIFIED'),
                        )
                    )
            if prov_create:
                FieldProvenance.objects.bulk_create(prov_create, batch_size=500)

            # 9. UniversityAdmissionPolicy (batched, respect is_locked on existing policies)
            pol_fields = [
                f for f in UniversityAdmissionPolicy._meta.fields
                if f.name not in ('id', 'university', 'faculty', 'campus', 'created_at', 'updated_at')
            ]
            pol_field_names = [f.name for f in pol_fields]
            pol_existing = {
                (p.university_id, p.policy_scope, p.policy_type, p.degree_level, p.applicant_country, p.faculty_name, p.department_name): p
                for p in UniversityAdmissionPolicy.objects.all()
            }
            pol_create, pol_update = [], []
            pol_locked_skipped = 0
            for r in fetch_rows('core_universityadmissionpolicy'):
                u_obj = uni_id_map.get(r['university_id'])
                if not u_obj:
                    continue
                key = (
                    u_obj.pk,
                    r['policy_scope'],
                    r['policy_type'],
                    r['degree_level'],
                    r['applicant_country'],
                    r.get('faculty_name', ''),
                    r.get('department_name', ''),
                )
                ex_pol = pol_existing.get(key)
                if ex_pol and ex_pol.is_locked:
                    pol_locked_skipped += 1
                    continue
                defaults = {f.name: _coerce_row_value(f, r[f.name]) for f in pol_fields if f.name in r}
                if ex_pol is None:
                    obj = UniversityAdmissionPolicy(university=u_obj, **defaults)
                    pol_existing[key] = obj
                    pol_create.append(obj)
                else:
                    changed = False
                    for k, v in defaults.items():
                        if getattr(ex_pol, k) != v:
                            setattr(ex_pol, k, v)
                            changed = True
                    if changed:
                        pol_update.append(ex_pol)
            if pol_create:
                UniversityAdmissionPolicy.objects.bulk_create(pol_create, batch_size=500)
            if pol_update:
                UniversityAdmissionPolicy.objects.bulk_update(pol_update, pol_field_names, batch_size=500)

            # 10. Verified EnglishRequirement, MoiPolicy, TuitionFee & CourseIntake
            eng_existing = {
                (e.university_id, e.course_id, e.test_type, e.applicant_country)
                for e in EnglishRequirement.objects.all()
            }
            eng_create = []
            for r in fetch_rows('core_englishrequirement'):
                u_obj = uni_id_map.get(r['university_id'])
                if not u_obj:
                    continue
                c_obj = course_id_map.get(r.get('course_id')) if r.get('course_id') else None
                cid = c_obj.pk if c_obj else None
                key = (u_obj.pk, cid, r['test_type'], r.get('applicant_country', 'International'))
                if key not in eng_existing:
                    eng_existing.add(key)
                    eng_create.append(
                        EnglishRequirement(
                            university=u_obj,
                            course=c_obj,
                            applicant_country=r.get('applicant_country', 'International'),
                            test_type=r['test_type'],
                            minimum_overall_score=r.get('minimum_overall_score'),
                            listening_requirement=r.get('listening_requirement'),
                            reading_requirement=r.get('reading_requirement'),
                            writing_requirement=r.get('writing_requirement'),
                            speaking_requirement=r.get('speaking_requirement'),
                            other_requirements=r.get('other_requirements', ''),
                            requirement_scope=r.get('requirement_scope', 'course'),
                            official_source_url=r.get('official_source_url', ''),
                            supporting_text=r.get('supporting_text', ''),
                            verification_status=r.get('verification_status', 'VERIFIED'),
                        )
                    )
            if eng_create:
                EnglishRequirement.objects.bulk_create(eng_create, batch_size=500)

            moi_existing = {
                (m.university_id, m.course_id, m.applicant_country)
                for m in MoiPolicy.objects.all()
            }
            moi_create = []
            for r in fetch_rows('core_moipolicy'):
                u_obj = uni_id_map.get(r['university_id'])
                if not u_obj:
                    continue
                c_obj = course_id_map.get(r.get('course_id')) if r.get('course_id') else None
                cid = c_obj.pk if c_obj else None
                key = (u_obj.pk, cid, r.get('applicant_country', 'Bangladesh'))
                if key not in moi_existing:
                    moi_existing.add(key)
                    moi_create.append(
                        MoiPolicy(
                            university=u_obj,
                            course=c_obj,
                            accepted=bool(r['accepted']) if r.get('accepted') is not None else None,
                            moi_status=r.get('moi_status', MoiPolicy.STATE_NOT_PUBLISHED),
                            applicant_country=r.get('applicant_country', 'Bangladesh'),
                            eligible_previous_institution=r.get('eligible_previous_institution', ''),
                            eligible_qualification=r.get('eligible_qualification', ''),
                            conditions=r.get('conditions', ''),
                            validity_period=r.get('validity_period', ''),
                            required_documents=r.get('required_documents', ''),
                            alternative_english_requirements=r.get('alternative_english_requirements', ''),
                            policy_scope=r.get('policy_scope', 'course'),
                            academic_year=r.get('academic_year', ''),
                            official_source_url=r.get('official_source_url', ''),
                            supporting_text=r.get('supporting_text', ''),
                            verification_status=r.get('verification_status', 'VERIFIED'),
                        )
                    )
            if moi_create:
                MoiPolicy.objects.bulk_create(moi_create, batch_size=500)

            tf_existing = {
                (tf.course_id, tf.applicant_category, tf.currency, tf.fee_type, tf.academic_year)
                for tf in TuitionFee.objects.all()
            }
            tf_create = []
            for r in fetch_rows('core_tuitionfee'):
                c_obj = course_id_map.get(r['course_id'])
                if not c_obj:
                    continue
                key = (
                    c_obj.pk,
                    r.get('applicant_category', 'International'),
                    r.get('currency', ''),
                    r.get('fee_type', 'annual'),
                    r.get('academic_year', ''),
                )
                if key not in tf_existing:
                    tf_existing.add(key)
                    tf_create.append(
                        TuitionFee(
                            course=c_obj,
                            applicant_category=r.get('applicant_category', 'International'),
                            currency=r.get('currency', ''),
                            annual_fee=r.get('annual_fee'),
                            total_program_fee=r.get('total_program_fee'),
                            fee_type=r.get('fee_type', 'annual'),
                            additional_fees=r.get('additional_fees', ''),
                            fee_unit=r.get('fee_unit', 'per year'),
                            academic_year=r.get('academic_year', ''),
                            effective_date=_coerce_row_value(TuitionFee._meta.get_field('effective_date'), r.get('effective_date')),
                            official_source_url=r.get('official_source_url', ''),
                            supporting_text=r.get('supporting_text', ''),
                            verification_status=r.get('verification_status', 'VERIFIED'),
                        )
                    )
            if tf_create:
                TuitionFee.objects.bulk_create(tf_create, batch_size=500)

            ci_existing = {(ci.course_id, ci.intake_name) for ci in CourseIntake.objects.all()}
            ci_create = []
            for r in fetch_rows('core_courseintake'):
                c_obj = course_id_map.get(r['course_id'])
                if not c_obj:
                    continue
                key = (c_obj.pk, r['intake_name'])
                if key not in ci_existing:
                    ci_existing.add(key)
                    ci_create.append(
                        CourseIntake(
                            course=c_obj,
                            intake_name=r['intake_name'],
                            intake_month=r.get('intake_month', ''),
                            intake_year=r.get('intake_year'),
                            application_open_date=r.get('application_open_date', ''),
                            application_deadline=r.get('application_deadline', ''),
                            international_deadline=r.get('international_deadline', ''),
                            duration_value=r.get('duration_value', ''),
                            duration_unit=r.get('duration_unit', ''),
                            study_mode=r.get('study_mode', ''),
                            is_expired=bool(r.get('is_expired')),
                            official_source_url=r.get('official_source_url', ''),
                            verification_status=r.get('verification_status', 'VERIFIED'),
                        )
                    )
            if ci_create:
                CourseIntake.objects.bulk_create(ci_create, batch_size=500)

            # 11. Field-level sync locks (FieldSyncPolicy & SyncSettings without auth users or daily sync activation)
            lock_existing = {
                (fl.university_id, fl.course_id, fl.field_name): fl
                for fl in FieldSyncPolicy.objects.all()
            }
            lock_created = 0
            for r in fetch_rows('core_fieldsyncpolicy'):
                u_obj = uni_id_map.get(r.get('university_id')) if r.get('university_id') else None
                c_obj = course_id_map.get(r.get('course_id')) if r.get('course_id') else None
                if r.get('course_id') and not c_obj:
                    continue
                if r.get('university_id') and not u_obj:
                    continue
                uid = u_obj.pk if u_obj else None
                cid = c_obj.pk if c_obj else None
                key = (uid, cid, r['field_name'])
                if key not in lock_existing:
                    FieldSyncPolicy.objects.create(
                        university=u_obj,
                        course=c_obj,
                        field_name=r['field_name'],
                        policy=r['policy'],
                        notes=r.get('notes', ''),
                    )
                    lock_created += 1

            src_sync_rows = fetch_rows('core_syncsettings')
            if src_sync_rows:
                s_row = src_sync_rows[0]
                cfg = sync_cfg
                cfg.default_update_policy = s_row.get('default_update_policy', cfg.default_update_policy)
                cfg.daily_sync_enabled = False
                cfg.daily_sync_hour = s_row.get('daily_sync_hour', cfg.daily_sync_hour)
                cfg.sync_interval_hours = s_row.get('sync_interval_hours', cfg.sync_interval_hours)
                cfg.default_max_pages_per_run = s_row.get('default_max_pages_per_run', cfg.default_max_pages_per_run)
                cfg.request_delay_ms = s_row.get('request_delay_ms', cfg.request_delay_ms)
                cfg.save()

            if options['dry_run']:
                transaction.set_rollback(True)

            self.stdout.write(
                self.style.SUCCESS(
                    f'Catalog sync {"(DRY-RUN ROLLED BACK) " if options["dry_run"] else ""}complete: '
                    f'{len(uni_id_map)} unis, {len(course_id_map)} courses, '
                    f'{len(acad_create)} created / {len(acad_update)} updated academic rules, '
                    f'{len(pol_create)} created / {len(pol_update)} updated / {pol_locked_skipped} locked admission policies, '
                    f'{len(eng_create)} new english reqs, {len(moi_create)} new MOI policies, '
                    f'{len(tf_create)} new tuition rows, {len(ci_create)} new intakes, '
                    f'{lock_created} new field locks, {len(prov_create)} new provenance rows.'
                )
            )
        src.close()
