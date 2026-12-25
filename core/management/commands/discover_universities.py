from django.core.management.base import BaseCommand
from django.db.models import Count, F, Q

from core.models import Country, University
from core.source_adapters import reconcile_country_university_coverage
from core.services.university_discovery import (
    OfficialDomainVerificationService,
    UniversityDataCollector,
    UniversityDiscoveryService,
)


class Command(BaseCommand):
    help = 'Discover recognized universities from official national sources and reconcile country coverage.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--country',
            type=str,
            help='Optional country name or slug (e.g. Australia, canada). Defaults to all 6 active countries.',
        )
        parser.add_argument(
            '--resolve-domains-limit',
            type=int,
            default=0,
            help='Resolve missing official websites/aliases from ROR & national detail pages (up to N directory detail fetches per country).',
        )
        parser.add_argument(
            '--verify-domains-limit',
            type=int,
            default=0,
            help='Optionally verify up to N unverified official websites per country.',
        )
        parser.add_argument(
            '--sync-courses-limit',
            type=int,
            default=0,
            help='Optionally collect courses from up to N verified websites per country.',
        )
        parser.add_argument(
            '--prioritize-zero-courses',
            action='store_true',
            help='Prioritize universities that currently have 0 active courses when running --sync-courses-limit.',
        )
        parser.add_argument(
            '--reconcile-only',
            action='store_true',
            help='Only recalculate CountryDiscoveryCoverage stats across selected countries.',
        )
        parser.add_argument(
            '--max-pages',
            type=int,
            default=15,
            help='Maximum pages to crawl per university during --sync-courses-limit.',
        )

    def handle(self, *args, **options):
        country_arg = (options.get('country') or '').strip()
        qs = Country.objects.filter(is_active=True).order_by('display_order', 'name')
        if country_arg:
            qs = qs.filter(slug__iexact=country_arg) | qs.filter(name__iexact=country_arg)

        countries = list(qs.distinct())
        if not countries:
            self.stderr.write(self.style.ERROR('No matching active countries found.'))
            return

        if options.get('reconcile_only'):
            for country in countries:
                cov = reconcile_country_university_coverage(country)
                self.stdout.write(
                    f'[RECONCILED] {country.name}: {cov.discovered_university_count} unis, '
                    f'{cov.universities_with_courses_count} with courses, '
                    f'{cov.bachelors_courses_count} B / {cov.masters_courses_count} M.'
                )
            return

        discovery = UniversityDiscoveryService()
        resolve_limit = max(0, options.get('resolve_domains_limit') or 0)
        verify_limit = max(0, options.get('verify_domains_limit') or 0)
        sync_limit = max(0, options.get('sync_courses_limit') or 0)
        prioritize_zero = bool(options.get('prioritize_zero_courses'))
        max_pages = max(1, min(100, options.get('max_pages') or 15))

        for country in countries:
            self.stdout.write(f'Discovering recognized universities for {country.name}...')
            job = discovery.discover_country(country)
            style = self.style.SUCCESS if job.status == job.STATUS_SUCCESS else self.style.WARNING
            self.stdout.write(style(f'[{job.get_status_display()}] {country.name}: {job.report_notes}'))

            if resolve_limit > 0:
                enrich = discovery.enrich_country_websites_and_directories(country, limit=resolve_limit)
                self.stdout.write(
                    f'  Domain/directory enrichment for {country.name}: '
                    f"{enrich['updated_websites']} websites updated, {enrich['imported_directory_courses']} MQA directory courses."
                )

            if verify_limit > 0:
                pending = (
                    University.objects.filter(country=country, is_active=True)
                    .exclude(official_website='')
                    .order_by('last_verified_date', 'name')[:verify_limit]
                )
                verified_ok = 0
                for uni in pending:
                    res = OfficialDomainVerificationService.verify_university_website(uni)
                    if res.get('verified'):
                        verified_ok += 1
                self.stdout.write(f'  Domain checks completed for {country.name}: {verified_ok}/{len(pending)} verified.')

            if sync_limit > 0:
                uni_qs = University.objects.filter(country=country, is_active=True).exclude(official_website='')
                if prioritize_zero:
                    uni_qs = uni_qs.annotate(
                        active_course_cnt=Count('courses', filter=Q(courses__is_active=True, courses__is_approved=True))
                    ).filter(active_course_cnt=0).order_by(F('qs_ranking').asc(nulls_last=True), 'name')
                else:
                    uni_qs = uni_qs.order_by('last_sync_at', F('qs_ranking').asc(nulls_last=True), 'name')
                targets = list(uni_qs[:sync_limit])
                for uni in targets:
                    res = UniversityDataCollector.collect_for_university(
                        uni,
                        max_pages=max_pages,
                        auto_publish=True,
                    )
                    run = res.get('course_sync_run')
                    if run:
                        self.stdout.write(
                            f'  [SYNC] {uni.name}: status={run.status}, pages={run.pages_checked}, discovered={run.discovered_count}'
                        )
                    run = res.get('course_sync_run')
                    if run:
                        self.stdout.write(f'  Course sync [{uni.name}]: {run.report_notes}')
