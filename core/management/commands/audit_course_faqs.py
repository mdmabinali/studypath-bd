"""Dry run by default. Only remove approval or clean safe UI chrome, never destroy records."""
import os
from pathlib import Path
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone
from core.course_discovery import resolve_field_policy
from core.course_title_rules import clean_program_title, extract_title_embedded_metadata, non_program_reason, without_icons
from core.models import Course, CourseChangeHistory, POLICY_LOCKED, SyncSettings


def candidates(include_urls=False):
    rows = Course.objects.filter(is_active=True, is_approved=True, is_duplicate_merged=False)
    for pk, name, src_url in rows.values_list('pk', 'name', 'official_source_url'):
        reason = non_program_reason(name, src_url if include_urls else '')
        if reason:
            yield pk, name, reason
        elif without_icons(name) != ' '.join((name or '').split()) or (
            include_urls and clean_program_title(name) != ' '.join((name or '').split())
        ):
            yield pk, name, 'Review icon or UI wrapper contamination'


def _build_policy_resolver(sync_settings):
    """Preload FieldSyncPolicy rules in 1 query to avoid N+1 remote DB round-trips."""
    from core.models import FieldSyncPolicy

    course_rules = {}
    uni_rules = {}
    global_rules = {}
    for rule in FieldSyncPolicy.objects.order_by('id'):
        if rule.course_id:
            course_rules.setdefault((rule.course_id, rule.field_name), rule.policy)
        elif rule.university_id:
            uni_rules.setdefault((rule.university_id, rule.field_name), rule.policy)
        else:
            global_rules.setdefault(rule.field_name, rule.policy)

    def _is_locked(course, field_name):
        if (course.pk, field_name) in course_rules:
            return course_rules[(course.pk, field_name)] == POLICY_LOCKED
        if course.sync_update_policy:
            return course.sync_update_policy == POLICY_LOCKED
        if (course.university_id, field_name) in uni_rules:
            return uni_rules[(course.university_id, field_name)] == POLICY_LOCKED
        if course.university.sync_update_policy:
            return course.university.sync_update_policy == POLICY_LOCKED
        if getattr(course.university, 'country_id', None) and getattr(course.university.country, 'sync_update_policy', ''):
            return course.university.country.sync_update_policy == POLICY_LOCKED
        if field_name in global_rules:
            return global_rules[field_name] == POLICY_LOCKED
        return sync_settings.default_update_policy == POLICY_LOCKED

    return _is_locked


@transaction.atomic
def quarantine(ids):
    id_list = sorted(set(ids))
    if not id_list:
        return
    settings = SyncSettings.objects.first() or SyncSettings()
    is_locked = _build_policy_resolver(settings)
    now = timezone.now()
    by_pk = {
        c.pk: c
        for c in Course.objects.filter(pk__in=id_list)
        .select_related('university__country')
        .select_for_update()
    }
    to_update = []
    history_rows = []
    for pk in id_list:
        c = by_pk.get(pk)
        if c is None:
            raise Course.DoesNotExist(f'Course matching query does not exist (pk={pk}).')
        if not c.is_approved or not c.is_active or c.is_duplicate_merged:
            continue
        reason = non_program_reason(c.name, c.official_source_url)
        if not reason or any(is_locked(c, field) for field in ('name', 'is_approved')):
            raise CommandError(f'Course {pk} is locked or not a confirmed candidate. No changes applied.')
        c.is_approved = False
        c.updated_at = now
        to_update.append(c)
        history_rows.append(
            CourseChangeHistory(
                course=c,
                university_id=c.university_id,
                field_name='is_approved',
                old_value='True',
                new_value='False',
                reason=f'FAQ audit: {reason} | {c.name}'[:255],
                change_source=CourseChangeHistory.SOURCE_MANUAL_ADMIN,
                source_url=(c.official_source_url or '')[:500],
            )
        )
    if to_update:
        Course.objects.bulk_update(to_update, ['is_approved', 'updated_at'], batch_size=250)
    if history_rows:
        CourseChangeHistory.objects.bulk_create(history_rows, batch_size=250)
    from core.views import invalidate_public_catalog_cache
    transaction.on_commit(invalidate_public_catalog_cache)


@transaction.atomic
def clean_or_dedup_titles():
    """Clean UI wrapper noise from verified program titles or quarantine if a clean duplicate exists."""
    settings = SyncSettings.objects.first() or SyncSettings()
    is_locked = _build_policy_resolver(settings)
    cleaned_count = 0
    deduped_count = 0
    skipped_locked = 0
    now = timezone.now()

    existing_by_key = {}
    for row in Course.objects.only(
        'id', 'university_id', 'degree_level', 'name',
        'is_active', 'is_approved', 'is_duplicate_merged',
    ).order_by('id'):
        key = (row.university_id, row.degree_level, (row.name or '').strip().lower())
        prev = existing_by_key.get(key)
        if prev is None or (
            not (prev.is_active and prev.is_approved and not prev.is_duplicate_merged)
            and (row.is_active and row.is_approved and not row.is_duplicate_merged)
        ):
            existing_by_key[key] = row

    rows = list(
        Course.objects.filter(is_active=True, is_approved=True, is_duplicate_merged=False)
        .select_related('university__country')
        .select_for_update()
        .order_by('id')
    )
    dedup_rows = []
    clean_rows = []
    history_rows = []

    for c in rows:
        if non_program_reason(c.name, c.official_source_url):
            continue
        target = clean_program_title(c.name)[:255]
        min_len = 2 if any('\uac00' <= ch <= '\ud7a3' for ch in target) else 6
        if not target or target == c.name or len(target) < min_len:
            continue
        if any(is_locked(c, field) for field in ('name', 'is_approved')):
            skipped_locked += 1
            continue

        tkey = (c.university_id, c.degree_level, target.strip().lower())
        dup = existing_by_key.get(tkey)
        old_name = c.name
        if dup is not None and dup.pk != c.pk:
            c.is_approved = False
            c.updated_at = now
            if dup.is_active and dup.is_approved and not dup.is_duplicate_merged:
                c.is_duplicate_merged = True
                c.canonical_course_id = dup.pk
            dedup_rows.append(c)
            history_rows.append(
                CourseChangeHistory(
                    course=c,
                    university_id=c.university_id,
                    field_name='is_approved',
                    old_value='True',
                    new_value='False',
                    reason=f'Title-clean collision duplicate of #{dup.pk} ({target})'[:255],
                    change_source=CourseChangeHistory.SOURCE_MANUAL_ADMIN,
                    source_url=(c.official_source_url or '')[:500],
                )
            )
            deduped_count += 1
        else:
            meta = extract_title_embedded_metadata(c.name)
            c.name = target
            c.updated_at = now
            if not c.official_course_name or any(
                marker in c.official_course_name.lower()
                for marker in ('find out more', 'more info about', '| entry year:', 'typical offer:')
            ):
                c.official_course_name = target
            for mfield in ('program_code', 'duration', 'intake', 'study_mode'):
                val = meta.get(mfield)
                if val and not (getattr(c, mfield) or '').strip() and not is_locked(c, mfield):
                    setattr(c, mfield, val[:120] if mfield != 'program_code' else val[:64])
            existing_by_key[tkey] = c
            clean_rows.append(c)
            history_rows.append(
                CourseChangeHistory(
                    course=c,
                    university_id=c.university_id,
                    field_name='name',
                    old_value=old_name[:255],
                    new_value=target[:255],
                    reason='Stripped UI wrapper/icon contamination from verified program title',
                    change_source=CourseChangeHistory.SOURCE_MANUAL_ADMIN,
                    source_url=(c.official_source_url or '')[:500],
                )
            )
            cleaned_count += 1

    if dedup_rows:
        Course.objects.bulk_update(
            dedup_rows,
            ['is_approved', 'is_duplicate_merged', 'canonical_course', 'updated_at'],
            batch_size=250,
        )
    if clean_rows:
        Course.objects.bulk_update(
            clean_rows,
            ['name', 'official_course_name', 'program_code', 'duration', 'intake', 'study_mode', 'updated_at'],
            batch_size=250,
        )
    if history_rows:
        CourseChangeHistory.objects.bulk_create(history_rows, batch_size=250)

    from core.views import invalidate_public_catalog_cache
    transaction.on_commit(invalidate_public_catalog_cache)
    return cleaned_count, deduped_count, skipped_locked


class Command(BaseCommand):
    help = 'List possible FAQs/non-programs. Optionally quarantine reviewed IDs on staging only.'

    def add_arguments(self, parser):
        parser.add_argument('--apply-ids', nargs='+', type=int)
        parser.add_argument('--apply-non-programs', action='store_true')
        parser.add_argument('--clean-titles', action='store_true')
        parser.add_argument('--include-urls', action='store_true')

    def handle(self, *args, **options):
        name = Path(str(connection.settings_dict['NAME'])).name
        allowed = (
            (connection.vendor == 'sqlite' and name == 'staging_pilot_phase4.sqlite3')
            or (connection.vendor == 'postgresql' and name == 'studypath_rehearsal_empty')
        )
        if not allowed or os.environ.get('VERCEL_ENV') == 'production':
            raise CommandError('Use the isolated StudyPath rehearsal database only.')
        if options['apply_ids']:
            quarantine(options['apply_ids'])
        if options['apply_non_programs']:
            settings = SyncSettings.objects.first() or SyncSettings()
            is_locked = _build_policy_resolver(settings)
            candidate_pairs = [
                (pk, title)
                for pk, title, reason in candidates(include_urls=True)
                if reason != 'Review icon or UI wrapper contamination'
            ]
            courses_by_pk = {
                c.pk: c
                for c in Course.objects.filter(pk__in=[pk for pk, _ in candidate_pairs]).select_related('university__country')
            }
            apply_pks = []
            for pk, title in candidate_pairs:
                c = courses_by_pk[pk]
                if any(is_locked(c, f) for f in ('name', 'is_approved')):
                    self.stdout.write(f'SKIP_LOCKED: {pk} | {title!r}')
                    continue
                apply_pks.append(pk)
            if apply_pks:
                quarantine(apply_pks)
            self.stdout.write(f'Quarantined non-programs: {len(apply_pks)}')
        if options['clean_titles']:
            cleaned, deduped, skipped = clean_or_dedup_titles()
            self.stdout.write(f'Title repair -> cleaned={cleaned}, deduped={deduped}, skipped_locked={skipped}')
        found = list(candidates(include_urls=options['include_urls'] or options['apply_non_programs']))
        for pk, title, reason in found:
            self.stdout.write(f'{pk} | {reason} | {title!r}')
        self.stdout.write(f'Remaining candidates: {len(found)}')
