from django.core.management.base import BaseCommand, CommandError

from core.course_discovery import run_university_discovery_sync
from core.models import Country, SourceSyncRun, SyncSettings, University
from core.qs_rankings import sync_qs_rankings
from core.source_adapters import reconcile_country_university_coverage


class Command(BaseCommand):
    help = (
        'Daily scheduled command: check approved university course sources for new programs '
        'and factual changes using field/course/university/global sync rules.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--university',
            type=str,
            help='Optional university slug or numeric ID to sync immediately.',
        )
        parser.add_argument(
            '--all-with-website',
            action='store_true',
            help='Sync all active universities that have an official website (ignores auto_sync_enabled).',
        )
        parser.add_argument(
            '--max-pages',
            type=int,
            default=None,
            help='Maximum pages to check per university (defaults to SyncSettings.default_max_pages_per_run).',
        )
        parser.add_argument(
            '--country',
            type=str,
            help='Optional country slug or name to sync active universities in that country.',
        )
        parser.add_argument(
            '--sync-qs',
            action='store_true',
            help='Check official QS World University Rankings source politely.',
        )
        parser.add_argument(
            '--reconcile-coverage',
            action='store_true',
            help='Update CountryDiscoveryCoverage statistics across all active countries.',
        )
        parser.add_argument(
            '--force',
            action='store_true',
            help='Run even if SyncSettings.daily_sync_enabled is False.',
        )

    def handle(self, *args, **options):
        sync_settings = SyncSettings.get_solo()
        uni_arg = options.get('university')

        if not sync_settings.daily_sync_enabled and not uni_arg and not options.get('force'):
            self.stdout.write(
                self.style.WARNING(
                    'Daily sync is disabled in University Sync Settings (enable it or pass --force).'
                )
            )
            return

        raw_max = options.get('max_pages')
        max_pages = (
            max(1, min(300, raw_max))
            if raw_max is not None
            else sync_settings.default_max_pages_per_run
        )

        if uni_arg:
            qs = University.objects.filter(is_active=True)
            if uni_arg.isdigit():
                qs = qs.filter(pk=int(uni_arg))
            else:
                qs = qs.filter(slug=uni_arg)
            universities = list(qs)
            if not universities:
                raise CommandError(f"Active university '{uni_arg}' was not found.")
        elif options.get('country'):
            country_arg = options['country'].strip()
            universities = list(
                University.objects.filter(is_active=True)
                .filter(country__slug__iexact=country_arg)
                .exclude(official_website='')
            )
            if not universities:
                universities = list(
                    University.objects.filter(is_active=True, country__name__iexact=country_arg).exclude(
                        official_website=''
                    )
                )
        elif options.get('all_with_website'):
            universities = list(
                University.objects.filter(is_active=True).exclude(official_website='')
            )
        else:
            universities = list(
                University.objects.filter(is_active=True, auto_sync_enabled=True)
            )

        if not universities:
            self.stdout.write(
                self.style.WARNING(
                    'No universities matched. Enable auto_sync_enabled in Django Admin or pass --university <slug>.'
                )
            )
            return

        for uni in universities:
            self.stdout.write(f'Syncing {uni.name}...')
            run = run_university_discovery_sync(
                university=uni,
                trigger_type=SourceSyncRun.TRIGGER_DAILY,
                max_pages=max_pages,
            )
            msg = f'[{run.get_status_display()}] {uni.name}: {run.report_notes}'
            if run.status == SourceSyncRun.STATUS_SUCCESS:
                self.stdout.write(self.style.SUCCESS(msg))
            elif run.status == SourceSyncRun.STATUS_PARTIAL:
                self.stdout.write(self.style.WARNING(msg))
            else:
                self.stdout.write(self.style.ERROR(msg))

        if options.get('sync_qs'):
            qs_report = sync_qs_rankings()
            self.stdout.write(f"[QS Rankings: {qs_report['status']}] {qs_report['message']}")

        if options.get('reconcile_coverage'):
            for country in Country.objects.filter(is_active=True):
                cov = reconcile_country_university_coverage(country)
                self.stdout.write(
                    f'[Coverage] {country.name}: discovered={cov.discovered_university_count}, '
                    f'ranked={cov.ranked_university_count}, unranked={cov.unranked_university_count}, '
                    f'incomplete={cov.incomplete_record_count}'
                )
