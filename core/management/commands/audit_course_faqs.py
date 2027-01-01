"""Dry run by default. Only remove approval or clean safe UI chrome, never destroy records."""
import os
from pathlib import Path
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from core.course_discovery import resolve_field_policy
from core.course_title_rules import clean_program_title, non_program_reason, without_icons
from core.models import Course, CourseChangeHistory, POLICY_LOCKED, SyncSettings


def candidates(include_urls=False):
    rows = Course.objects.filter(is_active=True, is_approved=True, is_duplicate_merged=False)
    for pk, name, src_url in rows.values_list('pk', 'name', 'official_source_url').iterator(chunk_size=500):
        reason = non_program_reason(name, src_url if include_urls else '')
        if reason:
            yield pk, name, reason
        elif without_icons(name) != ' '.join((name or '').split()) or (
            include_urls and clean_program_title(name) != ' '.join((name or '').split())
        ):
            yield pk, name, 'Review icon or UI wrapper contamination'


@transaction.atomic
def quarantine(ids):
    settings = SyncSettings.objects.first() or SyncSettings()
    for pk in sorted(set(ids)):
        c = Course.objects.select_for_update().get(pk=pk)
        if not c.is_approved or not c.is_active or c.is_duplicate_merged:
            continue
        reason = non_program_reason(c.name, c.official_source_url)
        if not reason or any(
            resolve_field_policy(c, field, settings)[0] == POLICY_LOCKED
            for field in ('name', 'is_approved')
        ):
            raise CommandError(f'Course {pk} is locked or not a confirmed candidate. No changes applied.')
        c.is_approved = False
        c.save(update_fields=['is_approved', 'updated_at'])
        CourseChangeHistory.objects.create(
            course=c,
            university_id=c.university_id,
            field_name='is_approved',
            old_value='True',
            new_value='False',
            reason=f'FAQ audit: {reason} | {c.name}'[:255],
            change_source=CourseChangeHistory.SOURCE_MANUAL_ADMIN,
            source_url=(c.official_source_url or '')[:500],
        )
    from core.views import invalidate_public_catalog_cache
    transaction.on_commit(invalidate_public_catalog_cache)


@transaction.atomic
def clean_or_dedup_titles():
    """Clean UI wrapper noise from verified program titles or quarantine if a clean duplicate exists."""
    settings = SyncSettings.objects.first() or SyncSettings()
    cleaned_count = 0
    deduped_count = 0
    skipped_locked = 0
    rows = Course.objects.filter(is_active=True, is_approved=True, is_duplicate_merged=False).select_for_update()
    for c in rows:
        if non_program_reason(c.name, c.official_source_url):
            continue
        target = clean_program_title(c.name)
        if not target or target == c.name or len(target) < 6:
            continue
        if any(resolve_field_policy(c, field, settings)[0] == POLICY_LOCKED for field in ('name', 'is_approved')):
            skipped_locked += 1
            continue
        dup = (
            Course.objects.filter(
                university_id=c.university_id,
                degree_level=c.degree_level,
                is_active=True,
                is_approved=True,
                is_duplicate_merged=False,
                name__iexact=target,
            )
            .exclude(pk=c.pk)
            .first()
        )
        old_name = c.name
        if dup is not None:
            c.is_approved = False
            c.is_duplicate_merged = True
            c.canonical_course = dup
            c.save(update_fields=['is_approved', 'is_duplicate_merged', 'canonical_course', 'updated_at'])
            CourseChangeHistory.objects.create(
                course=c,
                university_id=c.university_id,
                field_name='is_approved',
                old_value='True',
                new_value='False',
                reason=f'Title-clean collision duplicate of #{dup.pk} ({target})'[:255],
                change_source=CourseChangeHistory.SOURCE_MANUAL_ADMIN,
                source_url=(c.official_source_url or '')[:500],
            )
            deduped_count += 1
        else:
            c.name = target[:255]
            if not c.official_course_name or 'find out more' in c.official_course_name.lower() or 'more info about' in c.official_course_name.lower():
                c.official_course_name = target[:255]
                c.save(update_fields=['name', 'official_course_name', 'updated_at'])
            else:
                c.save(update_fields=['name', 'updated_at'])
            CourseChangeHistory.objects.create(
                course=c,
                university_id=c.university_id,
                field_name='name',
                old_value=old_name[:255],
                new_value=target[:255],
                reason='Stripped UI wrapper/icon contamination from verified program title',
                change_source=CourseChangeHistory.SOURCE_MANUAL_ADMIN,
                source_url=(c.official_source_url or '')[:500],
            )
            cleaned_count += 1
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
            apply_pks = []
            for pk, title, reason in candidates(include_urls=True):
                if reason == 'Review icon or UI wrapper contamination':
                    continue
                c = Course.objects.get(pk=pk)
                if any(resolve_field_policy(c, f, settings)[0] == POLICY_LOCKED for f in ('name', 'is_approved')):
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
