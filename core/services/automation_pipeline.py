"""
Autonomous global university discovery, missing data recovery, and resumable queue orchestration.
All crawling strictly runs in background jobs/commands and respects robots.txt, rate limits, and field locks.
"""

from datetime import timedelta
from django.db import transaction
from django.db.models import Count, F, Q
from django.utils import timezone

from core.course_discovery import (
    cleanup_noisy_faculty_departments,
    cleanup_noisy_scholarships,
    enrich_university_course_details,
    quarantine_invalid_courses,
    run_university_discovery_sync,
)
from core.models import (
    AcademicRequirement,
    Country,
    CrawlQueueTask,
    Course,
    OfficialSource,
    SyncSettings,
    University,
)
from core.qs_rankings import sync_qs_rankings
from core.services.course_deduplication import audit_and_merge_duplicates
from core.services.university_discovery import (
    OfficialDomainVerificationService,
    UniversityDiscoveryService,
)
from core.source_adapters import reconcile_country_university_coverage


class MissingDataRecoveryService:
    """Enqueue and recover missing websites, logos, courses, tuition fees, IELTS/PTE, and Bangladesh rules."""

    @staticmethod
    def enqueue_incomplete_targets(country=None, include_all_incomplete=True):
        """Idempotently populate resumable CrawlQueueTask work items prioritized by gap impact."""
        now = timezone.now()
        uni_qs = University.objects.filter(is_active=True)
        if country is not None:
            uni_qs = uni_qs.filter(country=country)

        created = 0
        # 1. Universities missing logos or local logo verification (bounded, finite deduplication)
        logo_targets = (
            uni_qs.exclude(official_website='')
            .filter(
                Q(logo_status__in=('', University.LOGO_MISSING, University.LOGO_REMOTE_ONLY))
                | Q(logo_storage_path='')
            )
            .order_by(F('qs_ranking').asc(nulls_last=True), 'id')
        )
        for u in logo_targets[:250]:
            has_recent_or_terminal = CrawlQueueTask.objects.filter(
                university=u,
                task_type=CrawlQueueTask.TYPE_LOGO,
            ).filter(
                Q(status__in=(CrawlQueueTask.STATUS_PENDING, CrawlQueueTask.STATUS_RUNNING, CrawlQueueTask.STATUS_BLOCKED))
                | Q(status=CrawlQueueTask.STATUS_FAILED, attempts__gte=F('max_attempts'))
                | Q(status=CrawlQueueTask.STATUS_COMPLETED, finished_at__gte=now - timedelta(hours=12))
            ).exists()
            if has_recent_or_terminal:
                continue
            CrawlQueueTask.objects.create(
                university=u,
                country=u.country,
                task_type=CrawlQueueTask.TYPE_LOGO,
                priority=15,
            )
            created += 1

        # 2. Universities with official_website but 0 active approved courses (respecting retry cooldown & block guard)
        zero_unis = (
            uni_qs.exclude(official_website='')
            .annotate(
                ac=Count(
                    'courses',
                    filter=Q(courses__is_active=True, courses__is_approved=True, courses__is_duplicate_merged=False),
                )
            )
            .filter(ac=0)
            .filter(Q(last_sync_at__isnull=True) | Q(last_sync_at__lt=now - timedelta(hours=12)))
            .order_by(F('qs_ranking').asc(nulls_last=True), 'id')
        )
        for u in zero_unis:
            has_recent_or_terminal = CrawlQueueTask.objects.filter(
                university=u,
                task_type=CrawlQueueTask.TYPE_CATALOGUE,
            ).filter(
                Q(status__in=(CrawlQueueTask.STATUS_PENDING, CrawlQueueTask.STATUS_RUNNING, CrawlQueueTask.STATUS_BLOCKED))
                | Q(status=CrawlQueueTask.STATUS_FAILED, attempts__gte=F('max_attempts'))
                | Q(status=CrawlQueueTask.STATUS_COMPLETED, finished_at__gte=now - timedelta(hours=12))
            ).exists()
            if has_recent_or_terminal:
                continue
            CrawlQueueTask.objects.create(
                university=u,
                country=u.country,
                task_type=CrawlQueueTask.TYPE_CATALOGUE,
                priority=20,
            )
            created += 1

        # 3. Universities with active courses missing tuition, English, or Bangladesh rules
        if include_all_incomplete:
            bd_course_ids = set(
                AcademicRequirement.objects.filter(applicant_country__iexact='Bangladesh')
                .values_list('course_id', flat=True)
            )
            detail_unis = (
                uni_qs.exclude(official_website='')
                .filter(courses__is_active=True, courses__is_approved=True, courses__is_duplicate_merged=False)
                .filter(
                    Q(
                        courses__tuition_fee__isnull=True,
                        courses__total_program_fee__isnull=True,
                        courses__semester_tuition_fee__isnull=True,
                    )
                    | Q(courses__min_ielts_overall__isnull=True)
                    | Q(courses__academic_background_requirements='')
                    | ~Q(courses__id__in=bd_course_ids)
                )
                .distinct()
                .order_by(F('qs_ranking').asc(nulls_last=True), 'id')
            )
            for u in detail_unis:
                has_recent_or_terminal = CrawlQueueTask.objects.filter(
                    university=u,
                    task_type=CrawlQueueTask.TYPE_DETAIL,
                ).filter(
                    Q(status__in=(CrawlQueueTask.STATUS_PENDING, CrawlQueueTask.STATUS_RUNNING, CrawlQueueTask.STATUS_BLOCKED))
                    | Q(status=CrawlQueueTask.STATUS_FAILED, attempts__gte=F('max_attempts'))
                    | Q(status=CrawlQueueTask.STATUS_COMPLETED, finished_at__gte=now - timedelta(hours=12))
                ).exists()
                if has_recent_or_terminal:
                    continue
                CrawlQueueTask.objects.create(
                    university=u,
                    country=u.country,
                    task_type=CrawlQueueTask.TYPE_DETAIL,
                    priority=35,
                )
                created += 1

        return created


class GlobalAutomationPipeline:
    """Controllable global discovery, recovery, synchronization, and verification orchestrator."""

    @staticmethod
    def set_control_state(state, note=''):
        cfg = SyncSettings.get_solo()
        cfg.sync_control_state = state
        if note:
            cfg.current_checkpoint_notes = note[:255]
        if state == SyncSettings.CONTROL_IDLE:
            cfg.next_scheduled_sync_at = timezone.now() + timedelta(hours=cfg.sync_interval_hours or 24)
        cfg.save(update_fields=['sync_control_state', 'current_checkpoint_notes', 'next_scheduled_sync_at', 'updated_at'])
        return cfg

    @classmethod
    def run_country_discovery_and_resolution(cls, countries=None, resolve_domains_limit=40, verify_domains_limit=20, fetcher=None):
        service = UniversityDiscoveryService(fetcher=fetcher)
        target_countries = list(
            countries if countries is not None else Country.objects.filter(is_active=True, auto_sync_enabled=True).order_by('display_order', 'name')
        )
        results = []
        for country in target_countries:
            cfg = SyncSettings.get_solo()
            if cfg.sync_control_state in (SyncSettings.CONTROL_PAUSED, SyncSettings.CONTROL_STOPPED):
                break
            res = service.discover_country_full_automated(
                country,
                resolve_domains_limit=resolve_domains_limit,
                verify_domains_limit=verify_domains_limit,
            )
            results.append(res)
        return results

    @classmethod
    def process_queue_batch(
        cls,
        max_tasks=20,
        max_pages=12,
        max_courses=10,
        country=None,
        auto_publish=True,
        fetcher=None,
    ):
        """
        Execute pending/resumable CrawlQueueTask records up to max_tasks with checkpoint saves
        and exponential retry backoff without ever restarting finished tasks.
        """
        cfg = SyncSettings.get_solo()
        if cfg.sync_control_state in (SyncSettings.CONTROL_PAUSED, SyncSettings.CONTROL_STOPPED):
            return {'processed': 0, 'completed': 0, 'blocked': 0, 'failed': 0, 'stopped_early': True}

        cls.set_control_state(SyncSettings.CONTROL_RUNNING, f'Running queue batch (max {max_tasks})')
        now = timezone.now()
        qs = CrawlQueueTask.objects.filter(status=CrawlQueueTask.STATUS_PENDING).filter(
            Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=now)
        )
        if country is not None:
            qs = qs.filter(country=country)
        else:
            qs = qs.filter(Q(country__isnull=True) | Q(country__auto_sync_enabled=True))

        tasks = list(qs.select_related('university', 'country').order_by('priority', 'created_at')[:max(1, max_tasks)])
        stats = {'processed': 0, 'completed': 0, 'blocked': 0, 'failed': 0, 'stopped_early': False}

        for candidate_task in tasks:
            cfg.refresh_from_db()
            if cfg.sync_control_state in (SyncSettings.CONTROL_PAUSED, SyncSettings.CONTROL_STOPPED):
                stats['stopped_early'] = True
                break

            # Atomic optimistic task claim prevents multiple workers from processing the same CrawlQueueTask
            with transaction.atomic():
                claimed = CrawlQueueTask.objects.filter(
                    pk=candidate_task.pk,
                    status=CrawlQueueTask.STATUS_PENDING,
                ).update(
                    status=CrawlQueueTask.STATUS_RUNNING,
                    started_at=timezone.now(),
                    attempts=F('attempts') + 1,
                )
            if not claimed:
                continue
            task = CrawlQueueTask.objects.select_related('university', 'country').get(pk=candidate_task.pk)
            cls.set_control_state(
                SyncSettings.CONTROL_RUNNING,
                f"Processing {task.country.name if task.country else 'Global'} / {task.university.name if task.university else task.task_type}",
            )

            try:
                summary = {}
                final_status = CrawlQueueTask.STATUS_COMPLETED

                if task.task_type == CrawlQueueTask.TYPE_LOGO and task.university:
                    res = OfficialDomainVerificationService.verify_university_website(task.university, fetcher=fetcher)
                    summary = res
                    if not res.get('verified'):
                        reason = (res.get('reason') or '').lower()
                        if 'blocked' in reason or 'robots.txt' in reason or '403' in reason:
                            final_status = CrawlQueueTask.STATUS_BLOCKED
                        else:
                            raise RuntimeError(res.get('reason') or 'Logo verification failed')

                elif task.task_type == CrawlQueueTask.TYPE_CATALOGUE and task.university:
                    run = run_university_discovery_sync(
                        task.university,
                        trigger_type='daily_command',
                        fetcher=fetcher,
                        max_pages=max_pages,
                        auto_publish=auto_publish,
                    )
                    summary = {
                        'sync_status': run.status,
                        'discovered': run.discovered_count,
                        'drafts': run.imported_drafts_count,
                        'auto_applied': run.auto_applied_count,
                        'notes': run.report_notes[:250],
                    }
                    if run.status == 'blocked':
                        final_status = CrawlQueueTask.STATUS_BLOCKED
                    elif run.status == 'failed' and run.discovered_count == 0:
                        raise RuntimeError(run.report_notes or 'Catalogue sync failed')
                    elif run.discovered_count > 0:
                        # Automatically ensure newly discovered programs get a bounded detail_enrichment task
                        has_det = CrawlQueueTask.objects.filter(
                            university=task.university,
                            task_type=CrawlQueueTask.TYPE_DETAIL,
                        ).filter(
                            Q(status__in=(CrawlQueueTask.STATUS_PENDING, CrawlQueueTask.STATUS_RUNNING, CrawlQueueTask.STATUS_BLOCKED))
                            | Q(status=CrawlQueueTask.STATUS_FAILED, attempts__gte=F('max_attempts'))
                        ).exists()
                        if not has_det:
                            CrawlQueueTask.objects.create(
                                university=task.university,
                                country=task.country,
                                task_type=CrawlQueueTask.TYPE_DETAIL,
                                priority=25,
                            )

                elif task.task_type == CrawlQueueTask.TYPE_DETAIL and task.university:
                    enr = enrich_university_course_details(
                        task.university,
                        max_courses=max_courses,
                        fetcher=fetcher,
                        only_incomplete=True,
                    )
                    summary = enr

                elif task.task_type == CrawlQueueTask.TYPE_QS:
                    summary = sync_qs_rankings(fetcher=fetcher)

                task.status = final_status
                task.result_summary = summary
                task.finished_at = timezone.now()
                task.last_error = summary.get('notes', '')[:400] if final_status == CrawlQueueTask.STATUS_BLOCKED else ''
                task.save(update_fields=['status', 'result_summary', 'finished_at', 'last_error', 'updated_at'])
                stats['processed'] += 1
                if final_status == CrawlQueueTask.STATUS_BLOCKED:
                    stats['blocked'] += 1
                else:
                    stats['completed'] += 1

            except Exception as exc:
                delay_mins = min(720, 2 ** max(1, task.attempts))
                task.status = CrawlQueueTask.STATUS_FAILED
                task.last_error = str(exc)[:1000]
                task.next_retry_at = timezone.now() + timedelta(minutes=delay_mins)
                task.finished_at = timezone.now()
                task.save(update_fields=['status', 'last_error', 'next_retry_at', 'finished_at', 'updated_at'])
                stats['processed'] += 1
                stats['failed'] += 1

        cfg.refresh_from_db()
        if cfg.sync_control_state == SyncSettings.CONTROL_RUNNING:
            cls.set_control_state(
                SyncSettings.CONTROL_IDLE,
                f"Last batch finished: {stats['completed']} ok, {stats['blocked']} blocked, {stats['failed']} failed.",
            )
        return stats

    @classmethod
    def process_all_permitted_queue(
        cls,
        country=None,
        batch_size=25,
        max_batches=40,
        max_seconds=None,
        max_pages=8,
        max_courses=12,
        auto_publish=True,
        fetcher=None,
    ):
        """
        Durable resumable queue loop that drains all executable pending CrawlQueueTask records
        across controlled batches, saving progress after every task until queue is exhausted or budget reached.
        """
        import time

        t0 = time.perf_counter()
        agg = {'batches': 0, 'processed': 0, 'completed': 0, 'blocked': 0, 'failed': 0, 'stopped_early': False}
        for _ in range(max(1, max_batches)):
            if max_seconds is not None and (time.perf_counter() - t0) >= max_seconds:
                agg['stopped_early'] = True
                break
            b_res = cls.process_queue_batch(
                max_tasks=batch_size,
                max_pages=max_pages,
                max_courses=max_courses,
                country=country,
                auto_publish=auto_publish,
                fetcher=fetcher,
            )
            agg['batches'] += 1
            for k in ('processed', 'completed', 'blocked', 'failed'):
                agg[k] += b_res.get(k, 0)
            if b_res.get('stopped_early'):
                agg['stopped_early'] = True
                break
            if b_res.get('processed', 0) == 0:
                break
        return agg

    @classmethod
    def run_post_batch_verification_and_reconciliation(cls):
        from core.services.data_quality_repair import run_all_phase42_corrections

        p42 = run_all_phase42_corrections(apply=True)
        cleanups = {
            'quarantined': quarantine_invalid_courses(apply=True).get('flagged_count', 0),
            'dedup_merged': audit_and_merge_duplicates(apply=True).get('duplicate_rows_merged', 0),
            'faculty_cleaned': cleanup_noisy_faculty_departments(apply=True).get('cleaned_faculty_departments', 0),
            'scholarships_cleaned': cleanup_noisy_scholarships(apply=True).get('deactivated_scholarships', 0),
            'phase42_corrections': p42,
        }
        for c in Country.objects.filter(is_active=True):
            reconcile_country_university_coverage(c)
        return cleanups
