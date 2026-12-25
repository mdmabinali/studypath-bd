"""Non-destructive idempotent catalog sync from local SQLite snapshot to remote Production Postgres."""

import sqlite3
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from core.models import (
    AcademicRequirement,
    Campus,
    Country,
    CountryDiscoveryCoverage,
    Course,
    CourseIntake,
    EnglishRequirement,
    FieldProvenance,
    MoiPolicy,
    Scholarship,
    SubjectTaxonomy,
    TuitionFee,
    University,
    UniversityAlias,
    UniversityRanking,
)


class Command(BaseCommand):
    help = (
        'Safely upsert verified catalog tables from local db.sqlite3 into the configured '
        'default PostgreSQL database without modifying student profiles or auth users.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--sqlite-path',
            type=str,
            default=str(Path(settings.BASE_DIR) / 'db.sqlite3'),
            help='Path to local SQLite database file.',
        )

    def handle(self, *args, **options):
        if connection.vendor != 'postgresql':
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

        self.stdout.write(f'Syncing verified catalog from {sqlite_path} -> PostgreSQL ({connection.settings_dict.get("NAME")})...')

        with transaction.atomic():
            # 1. Countries
            country_id_map = {}
            for r in fetch_rows('core_country'):
                obj, _ = Country.objects.update_or_create(
                    slug=r['slug'],
                    defaults={
                        'name': r['name'],
                        'display_name': r['display_name'],
                        'flag_emoji': r['flag_emoji'],
                        'display_order': r['display_order'],
                        'is_active': bool(r['is_active']),
                    },
                )
                country_id_map[r['id']] = obj

            # 2. SubjectTaxonomy
            from core.services.subject_taxonomy import ensure_subject_taxonomy
            ensure_subject_taxonomy()
            tax_slug_map = {t.slug: t for t in SubjectTaxonomy.objects.all()}

            # 3. Universities
            uni_id_map = {}
            uni_cols = {
                f.name for f in University._meta.fields
                if f.name not in ('id', 'country', 'created_at', 'updated_at')
            }
            for r in fetch_rows('core_university'):
                c_obj = country_id_map.get(r['country_id'])
                if not c_obj:
                    continue
                defaults = {'country': c_obj}
                for col in uni_cols:
                    if col in r and r[col] is not None:
                        defaults[col] = r[col]
                obj, _ = University.objects.update_or_create(
                    slug=r['slug'],
                    defaults=defaults,
                )
                uni_id_map[r['id']] = obj
            self.stdout.write(f'  Synced {len(uni_id_map)} universities.')

            # 4. CountryDiscoveryCoverage
            cov_cols = {
                f.name for f in CountryDiscoveryCoverage._meta.fields
                if f.name not in ('id', 'country')
            }
            for r in fetch_rows('core_countrydiscoverycoverage'):
                c_obj = country_id_map.get(r['country_id'])
                if not c_obj:
                    continue
                defaults = {col: r[col] for col in cov_cols if col in r and r[col] is not None}
                CountryDiscoveryCoverage.objects.update_or_create(country=c_obj, defaults=defaults)

            # 5. University Aliases, Campuses, Rankings
            for r in fetch_rows('core_universityalias'):
                u_obj = uni_id_map.get(r['university_id'])
                if not u_obj:
                    continue
                UniversityAlias.objects.get_or_create(
                    university=u_obj,
                    normalized_alias=r['normalized_alias'],
                    defaults={
                        'alias_name': r['alias_name'],
                        'source_name': r.get('source_name', ''),
                    },
                )
            for r in fetch_rows('core_campus'):
                u_obj = uni_id_map.get(r['university_id'])
                if not u_obj:
                    continue
                Campus.objects.update_or_create(
                    university=u_obj,
                    name=r['name'],
                    defaults={
                        'city': r.get('city', ''),
                        'state_province': r.get('state_province', ''),
                        'country_name': r.get('country_name', ''),
                        'address': r.get('address', ''),
                        'is_main': bool(r.get('is_main')),
                    },
                )
            for r in fetch_rows('core_universityranking'):
                u_obj = uni_id_map.get(r['university_id'])
                if not u_obj:
                    continue
                UniversityRanking.objects.update_or_create(
                    university=u_obj,
                    ranking_provider=r['ranking_provider'],
                    ranking_edition=r['ranking_edition'],
                    defaults={
                        'world_rank': r['world_rank'],
                        'rank_display_value': r.get('rank_display_value', ''),
                        'ranking_status': r.get('ranking_status', ''),
                        'official_ranking_url': r.get('official_ranking_url', ''),
                    },
                )

            # 6. Courses (preserving StudentProfile and custom remote rows)
            course_id_map = {}
            course_cols = {
                f.name for f in Course._meta.fields
                if f.name not in ('id', 'university', 'faculty', 'requirement_template', 'created_at', 'updated_at')
            }
            existing_courses = {}
            for c_existing in Course.objects.all():
                key_code = (c_existing.university_id, c_existing.degree_level, c_existing.program_code.lower()) if c_existing.program_code else None
                key_name = (c_existing.university_id, c_existing.degree_level, c_existing.name.lower())
                if key_code:
                    existing_courses[('code', key_code)] = c_existing
                existing_courses[('name', key_name)] = c_existing

            to_create = []
            create_src_ids = []
            to_update = []
            for r in fetch_rows('core_course'):
                u_obj = uni_id_map.get(r['university_id'])
                if not u_obj:
                    continue
                vals = {col: r[col] for col in course_cols if col in r}
                vals['university'] = u_obj
                code_val = (r.get('program_code') or '').strip()
                match = (
                    existing_courses.get(('code', (u_obj.pk, r['degree_level'], code_val.lower())))
                    if code_val
                    else existing_courses.get(('name', (u_obj.pk, r['degree_level'], r['name'].lower())))
                )
                if match is None:
                    c_new = Course(**vals)
                    to_create.append(c_new)
                    create_src_ids.append(r['id'])
                else:
                    for col, v in vals.items():
                        if col != 'university':
                            setattr(match, col, v)
                    to_update.append(match)
                    course_id_map[r['id']] = match

            if to_create:
                created_objs = Course.objects.bulk_create(to_create, batch_size=250)
                for src_cid, obj in zip(create_src_ids, created_objs):
                    course_id_map[src_cid] = obj
            if to_update:
                update_fields = [c for c in course_cols if c != 'university']
                Course.objects.bulk_update(to_update, update_fields, batch_size=250)
            self.stdout.write(f'  Synced courses: {len(to_create)} created, {len(to_update)} updated.')

            # 7. Scholarships
            for r in fetch_rows('core_scholarship'):
                u_obj = uni_id_map.get(r['university_id'])
                if not u_obj:
                    continue
                c_obj = course_id_map.get(r.get('course_id')) if r.get('course_id') else None
                Scholarship.objects.update_or_create(
                    university=u_obj,
                    course=c_obj,
                    name=r['name'],
                    defaults={
                        'amount_or_percentage': r.get('amount_or_percentage', ''),
                        'eligibility_criteria': r.get('eligibility_criteria', ''),
                        'min_gpa_cgpa': r.get('min_gpa_cgpa'),
                        'grading_scale': r.get('grading_scale', ''),
                        'deadline': r.get('deadline', ''),
                        'benefits': r.get('benefits', ''),
                        'official_website': r.get('official_website', ''),
                        'verification_status': r.get('verification_status', 'VERIFIED'),
                        'is_active': bool(r.get('is_active', True)),
                    },
                )

            # 8. AcademicRequirement, EnglishRequirement, TuitionFee, CourseIntake, FieldProvenance (bulk sync for enriched courses)
            import json
            acad_existing = {
                (a.course_id, a.applicant_country): a
                for a in AcademicRequirement.objects.all()
            }
            acad_create, acad_update = [], []
            for r in fetch_rows('core_academicrequirement'):
                c_obj = course_id_map.get(r['course_id'])
                if not c_obj:
                    continue
                acc_disc = r.get('accepted_disciplines')
                rel_disc = r.get('related_disciplines')
                if isinstance(acc_disc, str):
                    acc_disc = json.loads(acc_disc or '[]')
                if isinstance(rel_disc, str):
                    rel_disc = json.loads(rel_disc or '[]')
                fields = {
                    'qualification_level': r.get('qualification_level', ''),
                    'required_qualification': r.get('required_qualification', ''),
                    'required_degree_subject': r.get('required_degree_subject', ''),
                    'accepted_subjects': r.get('accepted_subjects', ''),
                    'accepted_disciplines': acc_disc or [],
                    'related_disciplines': rel_disc or [],
                    'required_modules': r.get('required_modules', ''),
                    'minimum_gpa': r.get('minimum_gpa'),
                    'maximum_gpa_scale': r.get('maximum_gpa_scale'),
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
                    for k, v in fields.items():
                        setattr(existing, k, v)
                    acad_update.append(existing)
            if acad_create:
                AcademicRequirement.objects.bulk_create(acad_create, batch_size=250)
            if acad_update:
                AcademicRequirement.objects.bulk_update(
                    acad_update,
                    [
                        'qualification_level', 'required_qualification', 'required_degree_subject',
                        'accepted_subjects', 'accepted_disciplines', 'related_disciplines',
                        'required_modules', 'minimum_gpa', 'maximum_gpa_scale',
                        'prerequisite_requirements', 'work_experience_requirement', 'portfolio_requirement',
                        'any_discipline', 'conversion_course', 'case_by_case',
                        'additional_requirements', 'official_source_url', 'supporting_text',
                        'rule_confidence', 'verification_status',
                    ],
                    batch_size=250,
                )

            # Sync FieldProvenance
            prov_existing = {
                (p.course_id, p.field_name): p
                for p in FieldProvenance.objects.all()
            }
            prov_create = []
            for r in fetch_rows('core_fieldprovenance'):
                c_obj = course_id_map.get(r.get('course_id')) if r.get('course_id') else None
                u_obj = uni_id_map.get(r.get('university_id')) if r.get('university_id') else None
                cid = c_obj.pk if c_obj else None
                if (cid, r['field_name']) not in prov_existing:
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
                FieldProvenance.objects.bulk_create(prov_create, batch_size=250)

            self.stdout.write(
                self.style.SUCCESS(
                    f'Catalog sync complete: {len(uni_id_map)} unis, {len(course_id_map)} courses, '
                    f'{len(acad_create) + len(acad_update)} academic rules, {len(prov_create)} new provenance rows.'
                )
            )
        src.close()
