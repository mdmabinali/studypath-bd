"""Resumable queued batch enrichment for universities, courses, logos, and QS rankings."""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db.models import Count, F, Q
from django.utils import timezone

from core.course_discovery import enrich_university_course_details
from core.models import (
    Country,
    CrawlQueueTask,
    Course,
    SyncSettings,
    University,
)
from core.qs_rankings import sync_qs_rankings
from core.services.university_discovery import UniversityDataCollector
from core.source_adapters import reconcile_country_university_coverage


class Command(BaseCommand):
    help = 'Enqueue and run resumable university/course enrichment batches with retry checkpoints.'

    def add_arguments(self, parser):
        parser.add_argument('--country', type=str, default='', help='Country name or slug.')
        parser.add_argument('--university', type=str, default='', help='Specific university slug.')
        parser.add_argument('--enqueue-missing', action='store_true', help='Enqueue zero-course universities and detail tasks.')
        parser.add_argument('--retry-failed', action='store_true', help='Re-queue failed tasks ready for retry.')
        parser.add_argument('--max-tasks', type=int, default=10, help='Maximum queue tasks to process in this batch.')
        parser.add_argument('--max-pages', type=int, default=20, help='Max catalogue pages per university.')
        parser.add_argument('--max-courses', type=int, default=40, help='Max individual course pages per university detail batch.')
        parser.add_argument('--sync-qs', action='store_true', help='Run polite QS ranking check after batch.')

    def _enqueue_missing(self, country_filter=None):
        uni_qs = University.objects.filter(is_active=True).exclude(official_website='')
        if country_filter:
            uni_qs = uni_qs.filter(country__in=country_filter)

        created = 0
        zeros = uni_qs.annotate(
            active_courses=Count('courses', filter=Q(courses__is_active=True, courses__is_approved=True))
        ).filter(active_courses=0).order_by(F('qs_ranking').asc(nulls_last=True), 'name')
        for u in zeros:
            _, is_new = CrawlQueueTask.objects.get_or_create(
                university=u,
                task_type=CrawlQueueTask.TYPE_CATALOGUE,
                status__in=(CrawlQueueTask.STATUS_PENDING, CrawlQueueTask.STATUS_RUNNING),
                defaults={'country': u.country, 'priority': 20},
            )
            if is_new:
                created += 1

        incomplete_unis = (
            uni_qs.filter(courses__is_active=True, courses__is_approved=True)
            .filter(
                Q(courses__tuition_fee__isnull=True)
                | Q(courses__min_ielts_overall__isnull=True)
                | Q(courses__academic_background_requirements='')
            )
            .distinct()
        )
        for u in incomplete_unis:
            _, is_new = CrawlQueueTask.objects.get_or_create(
                university=u,
                task_type=CrawlQueueTask.TYPE_DETAIL,
                status__in=(CrawlQueueTask.STATUS_PENDING, CrawlQueueTask.STATUS_RUNNING),
                defaults={'country': u.country, 'priority': 40},
            )
            if is_new:
                created += 1
        return created

    def handle(self, *args, **options):
        now = timezone.now()
        country_arg = (options.get('country') or '').strip()
        uni_arg = (options.get('university') or '').strip()
        countries = list(Country.objects.filter(is_active=True))
        if country_arg:
            countries = [
                c for c in countries
                if c.slug.lower() == country_arg.lower() or c.name.lower() == country_arg.lower()
            ]

        if uni_arg:
            uni = University.objects.filter(slug=uni_arg, is_active=True).first()
            if uni is None:
                self.stderr.write(self.style.ERROR(f'University not found: {uni_arg}'))
                return
            CrawlQueueTask.objects.get_or_create(
                university=uni,
                task_type=CrawlQueueTask.TYPE_DETAIL,
                status=CrawlQueueTask.STATUS_PENDING,
                defaults={'country': uni.country, 'priority': 10},
            )

        if options.get('enqueue_missing'):
            added = self._enqueue_missing(countries if country_arg else None)
            self.stdout.write(f'Enqueued {added} new crawl task(s).')

        if options.get('retry_failed'):
            requeued = CrawlQueueTask.objects.filter(
                status=CrawlQueueTask.STATUS_FAILED,
                attempts__lt=F('max_attempts'),
            ).update(status=CrawlQueueTask.STATUS_PENDING, next_retry_at=now)
            self.stdout.write(f'Re-queued {requeued} failed task(s).')

        qs = CrawlQueueTask.objects.filter(status=CrawlQueueTask.STATUS_PENDING).filter(
            Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=now)
        )
        if country_arg and countries:
            qs = qs.filter(country__in=countries)
        if uni_arg:
            qs = qs.filter(university__slug=uni_arg)

        tasks = list(qs.select_related('university', 'country').order_by('priority', 'created_at')[:max(1, options['max_tasks'])])
        processed = 0
        for task in tasks:
            task.status = CrawlQueueTask.STATUS_RUNNING
            task.started_at = timezone.now()
            task.attempts += 1
            task.save(update_fields=['status', 'started_at', 'attempts', 'updated_at'])
            try:
                if task.task_type == CrawlQueueTask.TYPE_CATALOGUE and task.university:
                    res = UniversityDataCollector.collect_for_university(
                        task.university,
                        max_pages=options['max_pages'],
                        auto_publish=True,
                    )
                    run = res.get('course_sync_run')
                    summary = {'sync_status': run.status if run else 'skipped', 'notes': run.report_notes if run else ''}
                elif task.task_type == CrawlQueueTask.TYPE_DETAIL and task.university:
                    audit = enrich_university_course_details(
                        task.university,
                        max_courses=options['max_courses'],
                        request_delay=0.05,
                        only_incomplete=True,
                    )
                    summary = audit
                elif task.task_type == CrawlQueueTask.TYPE_QS:
                    summary = sync_qs_rankings()
                else:
                    summary = {'skipped': True}
                task.status = CrawlQueueTask.STATUS_COMPLETED
                task.result_summary = summary
                task.finished_at = timezone.now()
                task.last_error = ''
                task.save(update_fields=['status', 'result_summary', 'finished_at', 'last_error', 'updated_at'])
                processed += 1
                self.stdout.write(self.style.SUCCESS(f'[OK] Task #{task.pk} {task}: {summary}'))
            except Exception as exc:
                delay_mins = min(720, 2 ** max(1, task.attempts))
                task.status = CrawlQueueTask.STATUS_FAILED
                task.last_error = str(exc)[:1000]
                task.next_retry_at = timezone.now() + timedelta(minutes=delay_mins)
                task.finished_at = timezone.now()
                task.save(update_fields=['status', 'last_error', 'next_retry_at', 'finished_at', 'updated_at'])
                self.stdout.write(self.style.WARNING(f'[RETRY] Task #{task.pk} failed: {exc}'))

        if options.get('sync_qs'):
            self.stdout.write(f"QS Sync: {sync_qs_rankings()}")

        for c in countries:
            cov = reconcile_country_university_coverage(c)
            self.stdout.write(f'Reconciled {c.name}: {cov.universities_with_courses_count}/{cov.discovered_university_count} active, B={cov.bachelors_courses_count}, M={cov.masters_courses_count}')
        self.stdout.write(f'Batch complete. Processed {processed}/{len(tasks)} task(s).')
