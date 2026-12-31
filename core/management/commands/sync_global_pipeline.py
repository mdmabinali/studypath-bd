"""Resumable command-line entrypoint for StudyPath BD's fully automated global pipeline."""

from django.core.management.base import BaseCommand, CommandError

from core.models import Country, CrawlQueueTask, SyncSettings
from core.services.automation_pipeline import GlobalAutomationPipeline, MissingDataRecoveryService


class Command(BaseCommand):
    help = (
        'Run controlled automated university discovery, missing data recovery, queue batches, '
        'or pause/resume/stop synchronization without mandatory manual data entry.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--mode',
            type=str,
            default='full',
            choices=['discover', 'recover', 'batch', 'batch-all', 'full', 'resume', 'retry-failed', 'pause', 'stop', 'reconcile', 'phase5'],
            help='Pipeline operation mode.',
        )
        parser.add_argument('--country', type=str, default='', help='Optional country slug or name.')
        parser.add_argument('--max-tasks', type=int, default=20, help='Maximum CrawlQueueTask items per batch.')
        parser.add_argument('--max-batches', type=int, default=30, help='Maximum batches when running batch-all mode.')
        parser.add_argument('--max-seconds', type=int, default=0, help='Optional time budget in seconds for batch-all mode (0 = unlimited).')
        parser.add_argument('--max-pages', type=int, default=12, help='Maximum pages per university discovery sync.')
        parser.add_argument('--max-courses', type=int, default=8, help='Maximum course detail pages per university.')
        parser.add_argument('--resolve-limit', type=int, default=50, help='Max domain/directory resolutions per country.')
        parser.add_argument('--verify-limit', type=int, default=20, help='Max domain/logo checks per country.')
        parser.add_argument(
            '--no-auto-publish',
            action='store_true',
            help='Keep all newly discovered programs as pending drafts instead of evidence-based auto-approval.',
        )

    def handle(self, *args, **options):
        mode = options['mode']
        country_arg = (options.get('country') or '').strip()
        target_country = None
        if country_arg:
            target_country = (
                Country.objects.filter(is_active=True, slug__iexact=country_arg).first()
                or Country.objects.filter(is_active=True, name__iexact=country_arg).first()
            )
            if target_country is None:
                raise CommandError(f"Active country '{country_arg}' was not found.")

        if mode == 'pause':
            GlobalAutomationPipeline.set_control_state(SyncSettings.CONTROL_PAUSED, 'Paused via CLI')
            self.stdout.write(self.style.WARNING('Synchronization state set to PAUSED.'))
            return
        if mode == 'stop':
            GlobalAutomationPipeline.set_control_state(SyncSettings.CONTROL_STOPPED, 'Stopped via CLI')
            self.stdout.write(self.style.WARNING('Synchronization state set to STOPPED.'))
            return
        if mode == 'resume':
            GlobalAutomationPipeline.set_control_state(SyncSettings.CONTROL_IDLE, 'Resumed via CLI')

        if mode == 'retry-failed':
            requeued = CrawlQueueTask.objects.filter(status=CrawlQueueTask.STATUS_FAILED).update(
                status=CrawlQueueTask.STATUS_PENDING,
                next_retry_at=None,
                last_error='',
            )
            self.stdout.write(self.style.SUCCESS(f'Re-queued {requeued} failed task(s).'))
            return

        if mode == 'reconcile':
            res = GlobalAutomationPipeline.run_post_batch_verification_and_reconciliation()
            self.stdout.write(self.style.SUCCESS(f'Reconciled database cleanly: {res}'))
            return
        if mode == 'phase5':
            res = GlobalAutomationPipeline.run_phase5_policy_and_recovery_sync(
                country=target_country,
                policy_limit=max(1, options['max_tasks']),
                zero_recovery_limit=max(0, options['verify_limit']),
            )
            self.stdout.write(self.style.SUCCESS(f'Phase 5 policy & recovery sync completed: {res}'))
            return

        if mode in ('discover', 'full'):
            countries_list = [target_country] if target_country else None
            disc = GlobalAutomationPipeline.run_country_discovery_and_resolution(
                countries=countries_list,
                resolve_domains_limit=max(0, options['resolve_limit']),
                verify_domains_limit=max(0, options['verify_limit']),
            )
            self.stdout.write(f'Discovery completed: {disc}')

        if mode in ('recover', 'full'):
            added = MissingDataRecoveryService.enqueue_incomplete_targets(country=target_country)
            self.stdout.write(f'Enqueued {added} recovery queue task(s).')

        if mode in ('batch', 'full', 'resume'):
            stats = GlobalAutomationPipeline.process_queue_batch(
                max_tasks=max(1, options['max_tasks']),
                max_pages=max(1, options['max_pages']),
                max_courses=max(1, options['max_courses']),
                country=target_country,
                auto_publish=not options['no_auto_publish'],
            )
            cleanups = GlobalAutomationPipeline.run_post_batch_verification_and_reconciliation()
            self.stdout.write(self.style.SUCCESS(f'Batch result: {stats} | Verification/Cleanup: {cleanups}'))
        elif mode == 'batch-all':
            max_sec = options['max_seconds'] if options['max_seconds'] > 0 else None
            stats = GlobalAutomationPipeline.process_all_permitted_queue(
                country=target_country,
                batch_size=max(1, options['max_tasks']),
                max_batches=max(1, options['max_batches']),
                max_seconds=max_sec,
                max_pages=max(1, options['max_pages']),
                max_courses=max(1, options['max_courses']),
                auto_publish=not options['no_auto_publish'],
            )
            cleanups = GlobalAutomationPipeline.run_post_batch_verification_and_reconciliation()
            self.stdout.write(self.style.SUCCESS(f'Batch-All result: {stats} | Verification/Cleanup: {cleanups}'))
