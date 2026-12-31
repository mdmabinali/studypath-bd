from datetime import date
import uuid

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html

from .course_discovery import (
    FACTUAL_COMPARE_FIELDS,
    approve_field_changes,
    approve_sync_drafts,
    reject_field_changes,
    rollback_change_history,
    run_university_discovery_sync,
)
from .csv_import import (
    CSV_TEMPLATE_COLUMNS,
    REQUIREMENT_TEMPLATE_FIELDS,
    build_csv_template_bytes,
    build_missing_courses_xlsx_bytes,
    decode_uploaded_csv,
    execute_csv_import,
    validate_csv_import,
)
from .source_adapters import generate_full_database_quality_audit
from .services.policy_engine import get_phase5_policy_metrics
from .forms import ApplyRequirementTemplateForm, CourseCSVImportForm
from .models import (
    AcademicRequirement,
    ApprovedCourseChange,
    Campus,
    Country,
    CountryDiscoveryCoverage,
    Course,
    CourseChangeHistory,
    CourseFieldChange,
    CourseIntake,
    CourseSyncDraft,
    CrawlQueueTask,
    DiscoveryJob,
    EligibilityResult,
    EnglishRequirement,
    Faculty,
    FailedWebsiteCheck,
    FieldProvenance,
    FieldSyncPolicy,
    LockedFieldPolicy,
    MoiPolicy,
    OfficialSource,
    POLICY_LOCKED,
    SynchronizationJob,
    TuitionFee,
    UniversityRanking,
    POLICY_REQUIRE_APPROVAL,
    PendingCourseChange,
    RejectedCourseChange,
    RequirementTemplate,
    Scholarship,
    SourceCheckLog,
    SourceSyncRun,
    StudentProfile,
    SubjectTaxonomy,
    SyncSettings,
    University,
    UniversityAdmissionPolicy,
    UniversityAlias,
)


admin.site.site_header = 'StudyPath BD Administration'
admin.site.site_title = 'StudyPath BD Admin'
admin.site.index_title = 'Manage Countries, Universities, Sync Rules & Change Reviews'


class CourseInline(admin.StackedInline):
    model = Course
    extra = 0
    fields = (
        ('name', 'program_code', 'degree_level'),
        ('duration', 'campus', 'intake'),
        ('tuition_fee', 'currency', 'tuition_academic_year', 'tuition_fee_period'),
        ('min_gpa_cgpa', 'grading_scale'),
        ('min_ielts_overall', 'min_ielts_listening', 'min_ielts_reading', 'min_ielts_writing', 'min_ielts_speaking'),
        'academic_background_requirements',
        'scholarship_details',
        ('official_source_url', 'verification_date', 'requirement_template'),
        ('sync_update_policy', 'is_approved', 'is_demo', 'is_active'),
    )


class UniversityFieldPolicyInline(admin.TabularInline):
    model = FieldSyncPolicy
    fk_name = 'university'
    extra = 0
    fields = ('field_name', 'policy', 'notes')

    def get_queryset(self, request):
        return super().get_queryset(request).filter(course__isnull=True)


class CourseFieldPolicyInline(admin.TabularInline):
    model = FieldSyncPolicy
    fk_name = 'course'
    extra = 0
    fields = ('field_name', 'policy', 'notes')


@admin.register(SyncSettings)
class SyncSettingsAdmin(admin.ModelAdmin):
    list_display = (
        'default_update_policy',
        'sync_control_state',
        'daily_sync_enabled',
        'daily_sync_hour',
        'sync_interval_hours',
        'default_max_pages_per_run',
        'high_confidence_threshold',
        'next_scheduled_sync_at',
        'updated_at',
    )

    def has_add_permission(self, request):
        return not SyncSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        SyncSettings.get_solo()
        return super().changelist_view(request, extra_context=extra_context)


@admin.register(FieldSyncPolicy)
class FieldSyncPolicyAdmin(admin.ModelAdmin):
    list_display = ('scope_label', 'field_name', 'policy', 'notes', 'updated_by', 'updated_at')
    list_filter = ('policy', 'field_name', 'university')
    search_fields = ('university__name', 'course__name', 'field_name', 'notes')
    list_select_related = ('university', 'course', 'updated_by')

    def save_model(self, request, obj, form, change):
        obj.updated_by = request.user
        super().save_model(request, obj, form, change)


@admin.register(LockedFieldPolicy)
class LockedFieldPolicyAdmin(admin.ModelAdmin):
    list_display = ('scope_label', 'field_name', 'policy', 'notes', 'updated_by', 'updated_at')
    list_filter = ('field_name', 'university')
    search_fields = ('university__name', 'course__name', 'field_name', 'notes')
    list_select_related = ('university', 'course', 'updated_by')
    actions = ('unlock_selected_fields',)

    def get_queryset(self, request):
        return super().get_queryset(request).filter(policy=POLICY_LOCKED)

    def has_add_permission(self, request):
        return False

    @admin.action(description='Unlock selected fields (switch to REQUIRE_APPROVAL)')
    def unlock_selected_fields(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        updated = queryset.update(policy=POLICY_REQUIRE_APPROVAL, updated_by=request.user)
        self.message_user(
            request,
            f'{updated} locked field(s) switched to REQUIRE_APPROVAL.',
            level=messages.SUCCESS,
        )


@admin.register(Country)
class CountryAdmin(admin.ModelAdmin):
    list_display = ('display_order', 'flag_emoji', 'name', 'display_name', 'sync_update_policy', 'auto_sync_enabled', 'is_active')
    list_display_links = ('name',)
    list_editable = ('display_order', 'sync_update_policy', 'auto_sync_enabled', 'is_active')
    prepopulated_fields = {'slug': ('name',)}
    search_fields = ('name', 'display_name')


@admin.register(University)
class UniversityAdmin(admin.ModelAdmin):
    change_form_template = 'admin/core/university/change_form.html'

    list_display = (
        'name',
        'country',
        'official_website',
        'sync_update_policy',
        'auto_sync_enabled',
        'last_sync_status',
        'last_sync_at',
        'is_demo',
        'is_active',
        'discover_sync_link',
        'import_courses_link',
    )
    list_filter = ('country', 'logo_status', 'ranking_status', 'sync_update_policy', 'auto_sync_enabled', 'last_sync_status', 'is_demo', 'is_active')
    search_fields = ('name', 'campus_location', 'official_website', 'country__name')
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('last_sync_at', 'last_sync_status', 'created_at', 'updated_at')
    inlines = [UniversityFieldPolicyInline, CourseInline]
    actions = ('sync_selected_universities_now', 'mark_universities_verified')
    fieldsets = (
        ('Quick Setup (Required: Country, Name, Official Website)', {
            'fields': (
                'country',
                'name',
                'slug',
                'logo_url',
                ('logo_status', 'logo_storage_path'),
                'logo_error',
                'official_website',
                'admission_website',
                'course_catalogue_url',
                ('campus_location', 'city', 'state_province'),
            ),
        }),
        ('Auto-Discovery & Daily Sync Settings', {
            'fields': ('adapter_key', 'sync_update_policy', 'auto_sync_enabled', 'last_sync_status', 'last_sync_at'),
        }),
        ('QS Ranking & Verification', {
            'fields': (
                ('qs_ranking', 'qs_ranking_year'),
                ('qs_source_url', 'qs_last_checked_at'),
                ('official_domain', 'recognition_status'),
                'last_verified_date',
                'is_demo',
                'is_active',
            ),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                'logo-report/',
                self.admin_site.admin_view(self.logo_report_view),
                name='core_university_logo_report',
            ),
            path(
                '<int:university_id>/discover-sync/',
                self.admin_site.admin_view(self.discover_sync_view),
                name='core_university_discover_sync',
            ),
        ]
        return custom_urls + urls

    def logo_report_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        from .services.university_discovery import OfficialDomainVerificationService

        counts = OfficialDomainVerificationService.reconcile_logo_statuses()
        country_slug = (request.GET.get('country') or '').strip()
        status_filter = (request.GET.get('status') or '').strip()
        qs = University.objects.filter(is_active=True).select_related('country').order_by('country__name', 'name')
        if country_slug:
            qs = qs.filter(country__slug=country_slug)
        if status_filter:
            qs = qs.filter(logo_status=status_filter)
        else:
            qs = qs.exclude(logo_status=University.LOGO_VERIFIED_LOCAL)
        return TemplateResponse(
            request,
            'admin/core/university/logo_report.html',
            {
                **self.admin_site.each_context(request),
                'title': 'University Logo Verification Report',
                'opts': self.model._meta,
                'counts': counts,
                'countries': Country.objects.filter(is_active=True).order_by('display_order', 'name'),
                'selected_country': country_slug,
                'selected_status': status_filter,
                'universities': qs[:200],
                'total_matching': qs.count(),
            },
        )

    @admin.display(description='Sync Now')
    def discover_sync_link(self, obj):
        url = reverse('admin:core_university_discover_sync', args=[obj.pk])
        return format_html('<a class="button" href="{}">Discover &amp; Sync Courses</a>', url)

    @admin.display(description='Bulk CSV')
    def import_courses_link(self, obj):
        url = f"{reverse('admin:core_course_import_csv')}?university={obj.pk}"
        return format_html('<a class="button" href="{}">Import CSV</a>', url)

    @admin.action(description='Mark selected universities as Verified (Non-Demo)')
    def mark_universities_verified(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        updated = queryset.update(is_demo=False, last_verified_date=date.today())
        self.message_user(
            request,
            f'{updated} university record(s) marked as Verified.',
            level=messages.SUCCESS,
        )

    @admin.action(description='Sync Now (Discover & check selected universities)')
    def sync_selected_universities_now(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        for uni in queryset:
            run = run_university_discovery_sync(
                university=uni,
                trigger_type=SourceSyncRun.TRIGGER_MANUAL,
                started_by=request.user,
            )
            lvl = messages.SUCCESS if run.status == SourceSyncRun.STATUS_SUCCESS else messages.WARNING
            self.message_user(request, f'{uni.name}: {run.report_notes}', level=lvl)

    def discover_sync_view(self, request, university_id):
        if not self.has_change_permission(request) and not self.has_add_permission(request):
            raise PermissionDenied

        university = get_object_or_404(University.objects.select_related('country'), pk=university_id)
        sync_run = None
        run_logs = []

        if request.method == 'POST':
            catalogue_override = (request.POST.get('course_catalogue_url') or '').strip()
            if catalogue_override != university.course_catalogue_url:
                university.course_catalogue_url = catalogue_override
                university.save(update_fields=['course_catalogue_url'])

            try:
                max_pages = max(1, min(150, int(request.POST.get('max_pages') or 30)))
            except ValueError:
                max_pages = 30

            sync_run = run_university_discovery_sync(
                university=university,
                trigger_type=SourceSyncRun.TRIGGER_MANUAL,
                started_by=request.user,
                max_pages=max_pages,
            )
            run_logs = list(sync_run.logs.order_by('-checked_at')[:100])
            if sync_run.status == SourceSyncRun.STATUS_SUCCESS:
                messages.success(request, sync_run.report_notes)
            elif sync_run.status == SourceSyncRun.STATUS_PARTIAL:
                messages.warning(request, sync_run.report_notes)
            else:
                messages.error(request, sync_run.report_notes)

        recent_runs = list(university.sync_runs.order_by('-started_at')[:5])
        pending_drafts_count = CourseSyncDraft.objects.filter(
            university=university,
            status=CourseSyncDraft.STATUS_PENDING,
        ).count()
        pending_field_changes_count = CourseFieldChange.objects.filter(
            university=university,
            status=CourseFieldChange.STATUS_PENDING,
        ).count()

        return TemplateResponse(
            request,
            'admin/core/university/discover_sync.html',
            {
                **self.admin_site.each_context(request),
                'title': f'Discover & Sync Courses — {university.name}',
                'opts': self.model._meta,
                'university': university,
                'sync_run': sync_run,
                'run_logs': run_logs,
                'recent_runs': recent_runs,
                'pending_drafts_count': pending_drafts_count,
                'pending_field_changes_count': pending_field_changes_count,
                'csv_fallback_url': f"{reverse('admin:core_course_import_csv')}?university={university.pk}",
                'drafts_review_url': (
                    f"{reverse('admin:core_coursesyncdraft_changelist')}?university__id__exact={university.pk}&status__exact=pending"
                ),
                'pending_updates_url': (
                    f"{reverse('admin:core_pendingcoursechange_changelist')}?university__id__exact={university.pk}"
                ),
            },
        )


@admin.register(RequirementTemplate)
class RequirementTemplateAdmin(admin.ModelAdmin):
    list_display = (
        'name',
        'degree_level',
        'min_ielts_overall',
        'min_gpa_cgpa',
        'grading_scale',
        'verification_date',
        'updated_at',
    )
    list_filter = ('degree_level',)
    search_fields = ('name', 'academic_background_requirements', 'notes')
    readonly_fields = ('created_at', 'updated_at')
    fieldsets = (
        ('Template Info', {
            'fields': ('name', 'degree_level', 'notes'),
        }),
        ('Verified Admission Requirements', {
            'fields': (
                ('min_gpa_cgpa', 'grading_scale'),
                ('min_ielts_overall', 'ielts_test_type'),
                ('min_ielts_listening', 'min_ielts_reading', 'min_ielts_writing', 'min_ielts_speaking'),
                'academic_background_requirements',
            ),
        }),
        ('Verification Reference', {
            'fields': ('official_source_url', 'verification_date'),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )


@admin.register(Course)
class CourseAdmin(admin.ModelAdmin):
    change_list_template = 'admin/core/course/change_list.html'
    change_form_template = 'admin/core/course/change_form.html'

    list_display = (
        'name',
        'program_code',
        'university',
        'degree_level',
        'tuition_fee',
        'currency',
        'min_ielts_overall',
        'min_pte_overall',
        'moi_policy',
        'sync_update_policy',
        'is_approved',
        'is_verified',
        'source_check_missing',
        'is_demo',
        'is_active',
        'duplicate_link',
    )
    list_filter = (
        'is_approved',
        'is_verified',
        'degree_level',
        'moi_policy',
        'sync_update_policy',
        'university__country',
        'university',
        'source_check_missing',
        'is_demo',
        'is_active',
        'requirement_template',
    )
    search_fields = (
        'name',
        'program_code',
        'university__name',
        'university__country__name',
        'academic_background_requirements',
        'scholarship_details',
    )
    list_per_page = 50
    list_select_related = ('university', 'university__country', 'requirement_template')
    readonly_fields = ('last_checked_at', 'created_at', 'updated_at')
    inlines = [CourseFieldPolicyInline]
    actions = (
        'mark_courses_active',
        'mark_courses_inactive',
        'mark_courses_verified_non_demo',
        'duplicate_selected_course',
        'apply_requirement_template',
    )
    fieldsets = (
        ('Program Basics', {
            'fields': (
                'university',
                ('name', 'program_code'),
                ('degree_level', 'faculty_department', 'study_mode'),
                'course_overview',
                ('duration', 'campus', 'intake'),
                ('application_opening_date', 'application_deadline'),
            ),
        }),
        ('Tuition & Scholarships', {
            'fields': (
                ('tuition_fee', 'currency'),
                ('tuition_academic_year', 'tuition_fee_period'),
                ('total_program_fee', 'tuition_source_url'),
                'additional_mandatory_fees',
                'scholarship_details',
                'scholarship_source_url',
            ),
        }),
        ('Admission & English Requirements (Leave blank if unknown)', {
            'fields': (
                ('min_ssc_gpa', 'min_hsc_gpa', 'min_bachelor_cgpa'),
                ('min_gpa_cgpa', 'grading_scale'),
                ('min_ielts_overall', 'ielts_test_type'),
                ('min_ielts_listening', 'min_ielts_reading', 'min_ielts_writing', 'min_ielts_speaking'),
                ('min_pte_overall', 'min_pte_band_notes'),
                ('moi_policy', 'moi_source_url'),
                'moi_notes',
                'academic_background_requirements',
                'subject_prerequisites',
                'additional_requirements',
                'requirement_template',
            ),
        }),
        ('Source, Sync Control & Approval Status', {
            'fields': (
                'official_source_url',
                ('entry_requirements_source_url', 'english_requirements_source_url'),
                'application_portal_url',
                'verification_date',
                'sync_update_policy',
                ('is_approved', 'is_verified', 'is_active', 'is_demo'),
                ('source_check_missing', 'last_checked_at'),
            ),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )

    def save_model(self, request, obj, form, change):
        """Record manual admin edits in CourseChangeHistory without silently unlocking locked fields."""
        old_values = {}
        if change and obj.pk:
            existing = Course.objects.filter(pk=obj.pk).first()
            if existing:
                old_values = {f: getattr(existing, f) for f in FACTUAL_COMPARE_FIELDS}

        super().save_model(request, obj, form, change)

        if old_values:
            for field_name, old_val in old_values.items():
                new_val = getattr(obj, field_name)
                if old_val != new_val:
                    CourseChangeHistory.objects.create(
                        university=obj.university,
                        course=obj,
                        field_name=field_name,
                        old_value='' if old_val is None else str(old_val),
                        new_value='' if new_val is None else str(new_val),
                        change_source=CourseChangeHistory.SOURCE_MANUAL_ADMIN,
                        source_url=obj.official_source_url,
                        reason='Manual edit in Django Admin',
                        changed_by=request.user,
                    )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                'data-quality/',
                self.admin_site.admin_view(self.data_quality_dashboard_view),
                name='core_course_data_quality',
            ),
            path(
                'export-missing-xlsx/',
                self.admin_site.admin_view(self.export_missing_xlsx_view),
                name='core_course_export_missing_xlsx',
            ),
            path(
                'csv-template/',
                self.admin_site.admin_view(self.download_csv_template_view),
                name='core_course_csv_template',
            ),
            path(
                'import-csv/',
                self.admin_site.admin_view(self.import_csv_view),
                name='core_course_import_csv',
            ),
        ]
        return custom_urls + urls

    def data_quality_dashboard_view(self, request):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied

        from .services.automation_pipeline import GlobalAutomationPipeline, MissingDataRecoveryService

        if request.method == 'POST':
            if not self.has_change_permission(request):
                raise PermissionDenied
            action_type = request.POST.get('action_type', '')
            if action_type == 'pause_sync':
                GlobalAutomationPipeline.set_control_state(SyncSettings.CONTROL_PAUSED, 'Paused from Admin Dashboard')
                self.message_user(request, 'Synchronization paused cleanly at current checkpoint.', level=messages.WARNING)
                return redirect('admin:core_course_data_quality')
            if action_type == 'stop_sync':
                GlobalAutomationPipeline.set_control_state(SyncSettings.CONTROL_STOPPED, 'Stopped from Admin Dashboard')
                self.message_user(request, 'Synchronization stopped cleanly.', level=messages.WARNING)
                return redirect('admin:core_course_data_quality')
            if action_type == 'resume_sync':
                GlobalAutomationPipeline.set_control_state(SyncSettings.CONTROL_IDLE, 'Resumed from Admin Dashboard')
                stats = GlobalAutomationPipeline.process_queue_batch(max_tasks=5, max_pages=8, max_courses=4)
                self.message_user(request, f"Resumed queue batch: {stats['completed']} completed, {stats['blocked']} blocked, {stats['failed']} failed.", level=messages.SUCCESS)
                return redirect('admin:core_course_data_quality')
            if action_type == 'discover_country':
                c_id = request.POST.get('country_id', '')
                target_countries = list(Country.objects.filter(pk=c_id, is_active=True)) if c_id else None
                res = GlobalAutomationPipeline.run_country_discovery_and_resolution(
                    countries=target_countries, resolve_domains_limit=15, verify_domains_limit=5
                )
                self.message_user(request, f'Country discovery completed: {res}', level=messages.SUCCESS)
                return redirect('admin:core_course_data_quality')
            if action_type == 'enqueue_missing':
                c_id = request.POST.get('country_id', '')
                country_obj = Country.objects.filter(pk=c_id, is_active=True).first() if c_id else None
                added = MissingDataRecoveryService.enqueue_incomplete_targets(country=country_obj)
                self.message_user(request, f'Enqueued {added} automated recovery task(s).', level=messages.SUCCESS)
                return redirect('admin:core_course_data_quality')
            if action_type == 'retry_failed':
                requeued = CrawlQueueTask.objects.filter(status=CrawlQueueTask.STATUS_FAILED).update(
                    status=CrawlQueueTask.STATUS_PENDING,
                    next_retry_at=timezone.now(),
                    last_error='',
                )
                self.message_user(
                    request,
                    f'Re-queued {requeued} failed crawl task(s) cleanly.',
                    level=messages.SUCCESS,
                )
                return redirect('admin:core_course_data_quality')
            if action_type == 'scan_university':
                uni_id = request.POST.get('university_id', '')
                uni = University.objects.filter(pk=uni_id, is_active=True).first()
                if not uni:
                    self.message_user(request, 'Please select a valid active university.', level=messages.ERROR)
                    return redirect('admin:core_course_data_quality')
                sync_run = run_university_discovery_sync(uni, trigger_type=SourceSyncRun.TRIGGER_MANUAL, max_pages=15)
                self.message_user(
                    request,
                    f'{uni.name}: {sync_run.get_status_display()} — {sync_run.report_notes}',
                    level=messages.SUCCESS if sync_run.status == SourceSyncRun.STATUS_SUCCESS else messages.WARNING,
                )
                return redirect('admin:core_course_data_quality')

        country_rows = generate_full_database_quality_audit()
        phase5_metrics = get_phase5_policy_metrics()
        active_courses = Course.objects.filter(is_active=True, is_approved=True, is_duplicate_merged=False)
        last_run = SourceSyncRun.objects.order_by('-started_at').first()
        cfg = SyncSettings.get_solo()
        pending_queue = CrawlQueueTask.objects.filter(status=CrawlQueueTask.STATUS_PENDING).count()
        completed_queue = CrawlQueueTask.objects.filter(status=CrawlQueueTask.STATUS_COMPLETED).count()
        running_queue = CrawlQueueTask.objects.filter(status=CrawlQueueTask.STATUS_RUNNING).count()
        blocked_queue = CrawlQueueTask.objects.filter(status=CrawlQueueTask.STATUS_BLOCKED).count()
        failed_queue = CrawlQueueTask.objects.filter(status=CrawlQueueTask.STATUS_FAILED).count()
        total_queue = pending_queue + completed_queue + running_queue + blocked_queue + failed_queue
        total_courses_cnt = active_courses.count()
        from django.conf import settings as dj_settings
        bd_covered_total = sum(r['bd_rules_covered'] for r in country_rows)
        equiv_total = sum(r.get('official_equivalency_rules', 0) for r in country_rows)
        generic_acad_total = sum(r.get('generic_academic_requirements', 0) for r in country_rows)
        missing_tuition_total = sum(r['missing_tuition'] for r in country_rows)
        missing_english_total = sum(r['missing_english'] for r in country_rows)
        summary = {
            'env_label': getattr(dj_settings, 'STUDYPATH_ENV_LABEL', 'local-sqlite'),
            'db_name': str(dj_settings.DATABASES['default'].get('NAME', '')),
            'total_universities': sum(r['active_universities'] for r in country_rows),
            'verified_universities': sum(r['total_recognized'] for r in country_rows),
            'verified_domains': sum(r['verified_domains'] for r in country_rows),
            'unis_without_courses': sum(r['universities_without_courses'] for r in country_rows),
            'verified_logos': sum(r['verified_logos'] for r in country_rows),
            'missing_logos': sum(r['missing_logos'] for r in country_rows),
            'qs_ranked': sum(r['qs_ranked'] for r in country_rows),
            'total_courses': total_courses_cnt,
            'tuition_covered': max(0, total_courses_cnt - missing_tuition_total),
            'missing_tuition': missing_tuition_total,
            'english_covered': max(0, total_courses_cnt - missing_english_total),
            'missing_scholarships_unis': sum(r['missing_scholarships_unis'] for r in country_rows),
            'missing_ielts': active_courses.filter(min_ielts_overall__isnull=True).count(),
            'missing_pte': active_courses.filter(min_pte_overall__isnull=True).count(),
            'bd_rules_covered': bd_covered_total,
            'official_equivalency_rules': equiv_total,
            'generic_academic_requirements': generic_acad_total,
            'missing_bangladesh': sum(r['missing_bangladesh_requirements'] for r in country_rows),
            'missing_intakes': sum(r['missing_intakes'] for r in country_rows),
            'missing_sources': sum(r['missing_source_urls'] for r in country_rows),
            'pending_drafts': sum(r['pending_drafts_only'] for r in country_rows),
            'unapproved_courses': sum(r['unapproved_courses'] for r in country_rows),
            'outdated_records': sum(r['outdated_records'] for r in country_rows),
            'restricted_websites': sum(r['restricted_websites'] for r in country_rows),
            'failed_websites': sum(r['failed_websites'] for r in country_rows),
            'total_tasks': total_queue,
            'completed_tasks': completed_queue,
            'running_tasks': running_queue,
            'blocked_tasks': blocked_queue,
            'failed_tasks': failed_queue,
            'pending_queue_tasks': pending_queue,
            'est_remaining_minutes': round((pending_queue * 12) / 60, 1) if pending_queue else 0,
            'last_checkpoint': CrawlQueueTask.objects.filter(finished_at__isnull=False).order_by('-finished_at').first(),
            'duplicate_records': sum(r['duplicate_records_merged'] for r in country_rows),
            'last_sync': last_run.started_at if last_run else None,
            'next_sync': cfg.next_scheduled_sync_at,
            'sync_control_state': cfg.sync_control_state,
            'checkpoint_notes': cfg.current_checkpoint_notes,
            'daily_sync_enabled': cfg.daily_sync_enabled,
            'phase5': phase5_metrics,
        }
        return TemplateResponse(
            request,
            'admin/core/data_quality_dashboard.html',
            {
                **self.admin_site.each_context(request),
                'title': 'Data Quality Dashboard',
                'opts': self.model._meta,
                'summary': summary,
                'country_rows': country_rows,
                'countries': Country.objects.filter(is_active=True).order_by('display_order', 'name'),
                'universities_for_scan': University.objects.filter(is_active=True).exclude(official_website='').select_related('country').order_by('country__name', 'name'),
            },
        )

    def export_missing_xlsx_view(self, request):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        from django.db.models import Q

        incomplete_qs = Course.objects.filter(
            is_active=True,
            is_approved=True,
            is_duplicate_merged=False,
        ).filter(
            Q(tuition_fee__isnull=True)
            | Q(min_ielts_overall__isnull=True)
            | Q(academic_background_requirements='')
            | Q(intake='')
        ).order_by('university__country__name', 'university__name', 'name')
        xlsx_bytes = build_missing_courses_xlsx_bytes(incomplete_qs, limit=500)
        resp = HttpResponse(
            xlsx_bytes,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        resp['Content-Disposition'] = 'attachment; filename="studypath_missing_courses_data.xlsx"'
        return resp

    @admin.display(description='Copy')
    def duplicate_link(self, obj):
        url = f"{reverse('admin:core_course_add')}?duplicate_from={obj.pk}"
        return format_html('<a class="button" href="{}">Duplicate</a>', url)

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        source_id = request.GET.get('duplicate_from')
        if source_id and self.has_add_permission(request):
            source = Course.objects.filter(pk=source_id).first()
            if source is not None:
                initial.update({
                    'university': source.university_id,
                    'name': f'{source.name} (Copy)',
                    'program_code': '',
                    'degree_level': source.degree_level,
                    'tuition_fee': source.tuition_fee,
                    'currency': source.currency,
                    'tuition_academic_year': source.tuition_academic_year,
                    'tuition_fee_period': source.tuition_fee_period,
                    'duration': source.duration,
                    'campus': source.campus,
                    'intake': source.intake,
                    'min_ielts_overall': source.min_ielts_overall,
                    'min_ielts_listening': source.min_ielts_listening,
                    'min_ielts_reading': source.min_ielts_reading,
                    'min_ielts_writing': source.min_ielts_writing,
                    'min_ielts_speaking': source.min_ielts_speaking,
                    'min_gpa_cgpa': source.min_gpa_cgpa,
                    'grading_scale': source.grading_scale,
                    'academic_background_requirements': source.academic_background_requirements,
                    'scholarship_details': source.scholarship_details,
                    'official_source_url': source.official_source_url,
                    'verification_date': None,
                    'requirement_template': source.requirement_template_id,
                    'is_approved': source.is_approved,
                    'is_demo': source.is_demo,
                    'is_active': source.is_active,
                })
        return initial

    @admin.action(description='Mark selected courses as Active')
    def mark_courses_active(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        updated = queryset.update(is_active=True)
        self.message_user(request, f'{updated} course(s) marked as Active.', level=messages.SUCCESS)

    @admin.action(description='Mark selected courses as Inactive')
    def mark_courses_inactive(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        updated = queryset.update(is_active=False)
        self.message_user(request, f'{updated} course(s) marked as Inactive.', level=messages.SUCCESS)

    @admin.action(description='Mark selected courses as Verified (Non-Demo)')
    def mark_courses_verified_non_demo(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        updated = queryset.update(is_demo=False, is_verified=True, verification_date=date.today())
        self.message_user(
            request,
            f'{updated} course(s) marked as Non-Demo. Confirm official source links are filled.',
            level=messages.SUCCESS,
        )

    @admin.action(description='Duplicate selected course into an unsaved form')
    def duplicate_selected_course(self, request, queryset):
        if not self.has_add_permission(request):
            raise PermissionDenied
        if queryset.count() != 1:
            self.message_user(
                request,
                'Please select exactly 1 course to duplicate into an unsaved copy form.',
                level=messages.WARNING,
            )
            return None
        course = queryset.first()
        return redirect(f"{reverse('admin:core_course_add')}?duplicate_from={course.pk}")

    @admin.action(description='Apply a verified requirement template to selected courses')
    def apply_requirement_template(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied

        selected_ids = list(queryset.values_list('pk', flat=True))
        if request.POST.get('apply_confirm') == '1':
            form = ApplyRequirementTemplateForm(request.POST)
            if form.is_valid():
                template = form.cleaned_data['requirement_template']
                overwrite = form.cleaned_data['overwrite_existing']
                courses = list(Course.objects.filter(pk__in=selected_ids).select_related('university'))

                mismatched = [c for c in courses if c.degree_level != template.degree_level]
                if mismatched:
                    names = ', '.join(c.name for c in mismatched[:5])
                    self.message_user(
                        request,
                        f"Degree level mismatch: '{template.name}' is for "
                        f"{template.get_degree_level_display()}, cannot apply to: {names}.",
                        level=messages.ERROR,
                    )
                    return TemplateResponse(
                        request,
                        'admin/core/course/apply_template.html',
                        {
                            **self.admin_site.each_context(request),
                            'title': 'Apply Requirement Template',
                            'opts': self.model._meta,
                            'courses': courses,
                            'form': form,
                            'action_checkbox_name': admin.helpers.ACTION_CHECKBOX_NAME,
                        },
                    )

                with transaction.atomic():
                    for course in courses:
                        for field_name in REQUIREMENT_TEMPLATE_FIELDS:
                            tmpl_val = getattr(template, field_name)
                            if tmpl_val is None or tmpl_val == '':
                                continue
                            current_val = getattr(course, field_name)
                            if overwrite or current_val is None or current_val == '':
                                setattr(course, field_name, tmpl_val)
                        course.requirement_template = template
                        course.full_clean()
                        course.save()

                self.message_user(
                    request,
                    f"Applied template '{template.name}' to {len(courses)} course(s).",
                    level=messages.SUCCESS,
                )
                return redirect('admin:core_course_changelist')
        else:
            form = ApplyRequirementTemplateForm()

        courses = list(queryset.select_related('university'))
        return TemplateResponse(
            request,
            'admin/core/course/apply_template.html',
            {
                **self.admin_site.each_context(request),
                'title': 'Apply Verified Requirement Template',
                'opts': self.model._meta,
                'courses': courses,
                'form': form,
                'action_checkbox_name': admin.helpers.ACTION_CHECKBOX_NAME,
            },
        )

    def download_csv_template_view(self, request):
        if not self.has_view_or_change_permission(request) and not self.has_add_permission(request):
            raise PermissionDenied
        response = HttpResponse(build_csv_template_bytes(), content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="studypath_courses_import_template.csv"'
        return response

    def import_csv_view(self, request):
        if not self.has_add_permission(request):
            raise PermissionDenied

        preview = None
        selected_university = None
        selected_template = None
        import_mode = CourseCSVImportForm.IMPORT_CREATE_ONLY
        confirm_token = None

        if request.method == 'POST' and request.POST.get('step') == 'confirm':
            confirm_token = request.POST.get('confirm_token', '')
            pending_store = request.session.get('pending_csv_imports', {})
            pending = pending_store.get(confirm_token)

            if not pending:
                messages.error(
                    request,
                    'The import preview session expired or was already used. Please upload the CSV again.',
                )
                return redirect('admin:core_course_import_csv')

            import_mode = pending['import_mode']
            if import_mode == CourseCSVImportForm.IMPORT_UPDATE_EXISTING and not self.has_change_permission(request):
                raise PermissionDenied

            selected_university = University.objects.filter(pk=pending['university_id']).first()
            selected_template = (
                RequirementTemplate.objects.filter(pk=pending['requirement_template_id']).first()
                if pending.get('requirement_template_id')
                else None
            )
            if selected_university is None:
                messages.error(request, 'Selected university no longer exists.')
                return redirect('admin:core_course_import_csv')

            try:
                summary = execute_csv_import(
                    csv_text=pending['csv_text'],
                    university=selected_university,
                    import_mode=import_mode,
                    requirement_template=selected_template,
                    actor=request.user,
                )
            except ValidationError as exc:
                messages.error(request, f'Import aborted (rolled back): {exc}')
                preview = validate_csv_import(
                    csv_text=pending['csv_text'],
                    university=selected_university,
                    import_mode=import_mode,
                    requirement_template=selected_template,
                )
                form = CourseCSVImportForm(initial={
                    'university': selected_university,
                    'import_mode': import_mode,
                    'requirement_template': selected_template,
                })
            else:
                pending_store.pop(confirm_token, None)
                request.session['pending_csv_imports'] = pending_store
                request.session.modified = True
                messages.success(
                    request,
                    f"Successfully imported courses for {selected_university.name}: "
                    f"{summary['created_count']} created, {summary['updated_count']} updated.",
                )
                return redirect(
                    f"{reverse('admin:core_course_changelist')}?university__id__exact={selected_university.pk}"
                )
        elif request.method == 'POST':
            form = CourseCSVImportForm(request.POST, request.FILES)
            if form.is_valid():
                selected_university = form.cleaned_data['university']
                import_mode = form.cleaned_data['import_mode']
                selected_template = form.cleaned_data['requirement_template']
                uploaded_file = form.cleaned_data['csv_file']

                if import_mode == CourseCSVImportForm.IMPORT_UPDATE_EXISTING and not self.has_change_permission(request):
                    raise PermissionDenied

                try:
                    csv_text = decode_uploaded_csv(uploaded_file)
                except ValidationError as exc:
                    form.add_error('csv_file', exc)
                else:
                    preview = validate_csv_import(
                        csv_text=csv_text,
                        university=selected_university,
                        import_mode=import_mode,
                        requirement_template=selected_template,
                    )
                    if preview['can_import']:
                        confirm_token = uuid.uuid4().hex
                        pending_store = request.session.get('pending_csv_imports', {})
                        if len(pending_store) >= 3:
                            oldest_key = next(iter(pending_store))
                            pending_store.pop(oldest_key, None)
                        pending_store[confirm_token] = {
                            'university_id': selected_university.pk,
                            'import_mode': import_mode,
                            'requirement_template_id': selected_template.pk if selected_template else None,
                            'csv_text': csv_text,
                        }
                        request.session['pending_csv_imports'] = pending_store
                        request.session.modified = True
        else:
            initial = {}
            uni_id = request.GET.get('university')
            if uni_id and University.objects.filter(pk=uni_id).exists():
                initial['university'] = uni_id
            form = CourseCSVImportForm(initial=initial)

        return TemplateResponse(
            request,
            'admin/core/course/csv_import.html',
            {
                **self.admin_site.each_context(request),
                'title': 'Bulk Import Courses (CSV)',
                'opts': self.model._meta,
                'form': form,
                'preview': preview,
                'selected_university': selected_university,
                'selected_template': selected_template,
                'import_mode': import_mode,
                'confirm_token': confirm_token,
                'template_columns': CSV_TEMPLATE_COLUMNS,
            },
        )


@admin.register(PendingCourseChange)
class PendingCourseChangeAdmin(admin.ModelAdmin):
    list_display = (
        'course',
        'university',
        'field_name',
        'old_value',
        'proposed_value',
        'confidence',
        'reason',
        'detected_at',
        'source_link',
        'review_link',
    )
    list_filter = ('university', 'field_name', 'confidence')
    search_fields = ('course__name', 'university__name', 'field_name', 'proposed_value', 'reason')
    list_select_related = ('course', 'university', 'sync_run')
    readonly_fields = [f.name for f in CourseFieldChange._meta.fields]
    actions = ('approve_selected_changes', 'reject_selected_changes', 'lock_selected_course_fields')

    def get_queryset(self, request):
        return super().get_queryset(request).filter(status=CourseFieldChange.STATUS_PENDING)

    def has_add_permission(self, request):
        return False

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                '<int:change_id>/review/',
                self.admin_site.admin_view(self.review_change_view),
                name='core_pendingcoursechange_review',
            ),
        ]
        return custom_urls + urls

    @admin.display(description='Source URL')
    def source_link(self, obj):
        if not obj.source_url:
            return '—'
        return format_html('<a href="{}" target="_blank" rel="noopener noreferrer">Source ↗</a>', obj.source_url)

    @admin.display(description='Review')
    def review_link(self, obj):
        url = reverse('admin:core_pendingcoursechange_review', args=[obj.pk])
        return format_html('<a class="button" href="{}">Review / Decide</a>', url)

    def review_change_view(self, request, change_id):
        if not self.has_change_permission(request):
            raise PermissionDenied
        change_obj = get_object_or_404(
            CourseFieldChange.objects.select_related('course', 'university'),
            pk=change_id,
        )

        if request.method == 'POST':
            decision = request.POST.get('decision')
            qs = CourseFieldChange.objects.filter(pk=change_obj.pk)
            if decision == 'approve':
                approve_field_changes(qs, reviewer=request.user)
                messages.success(request, f'Approved {change_obj.field_name} update on {change_obj.course.name}.')
            elif decision == 'reject':
                reject_field_changes(qs, reviewer=request.user)
                messages.info(request, f'Rejected {change_obj.field_name} update.')
            elif decision == 'lock':
                reject_field_changes(qs, reviewer=request.user)
                FieldSyncPolicy.objects.update_or_create(
                    course=change_obj.course,
                    field_name=change_obj.field_name,
                    defaults={
                        'university': change_obj.university,
                        'policy': POLICY_LOCKED,
                        'notes': 'Locked from Change Review Dashboard',
                        'updated_by': request.user,
                    },
                )
                messages.warning(
                    request,
                    f'Rejected change and LOCKED {change_obj.field_name} for {change_obj.course.name}.',
                )
            return redirect('admin:core_pendingcoursechange_changelist')

        return TemplateResponse(
            request,
            'admin/core/pendingcoursechange/review_change.html',
            {
                **self.admin_site.each_context(request),
                'title': f'Review Pending Update — {change_obj.course.name}',
                'opts': self.model._meta,
                'change_obj': change_obj,
            },
        )

    @admin.action(description='Approve selected updates & apply to courses')
    def approve_selected_changes(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        count = approve_field_changes(queryset, reviewer=request.user)
        self.message_user(request, f'{count} update(s) approved and applied.', level=messages.SUCCESS)

    @admin.action(description='Reject selected updates (keep existing values)')
    def reject_selected_changes(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        count = reject_field_changes(queryset, reviewer=request.user)
        self.message_user(request, f'{count} update(s) rejected.', level=messages.INFO)

    @admin.action(description='Reject & LOCK selected course fields')
    def lock_selected_course_fields(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        locked_cnt = 0
        with transaction.atomic():
            for change_obj in queryset.select_related('course', 'university'):
                FieldSyncPolicy.objects.update_or_create(
                    course=change_obj.course,
                    field_name=change_obj.field_name,
                    defaults={
                        'university': change_obj.university,
                        'policy': POLICY_LOCKED,
                        'notes': 'Locked from Pending Updates',
                        'updated_by': request.user,
                    },
                )
                locked_cnt += 1
            reject_field_changes(queryset, reviewer=request.user)
        self.message_user(request, f'Rejected and locked {locked_cnt} course field(s).', level=messages.WARNING)


@admin.register(ApprovedCourseChange)
class ApprovedCourseChangeAdmin(admin.ModelAdmin):
    list_display = (
        'course',
        'university',
        'field_name',
        'old_value',
        'proposed_value',
        'applied_automatically',
        'confidence',
        'reviewed_by',
        'reviewed_at',
    )
    list_filter = ('applied_automatically', 'university', 'field_name')
    search_fields = ('course__name', 'university__name', 'field_name', 'proposed_value')
    list_select_related = ('course', 'university', 'reviewed_by')
    readonly_fields = [f.name for f in CourseFieldChange._meta.fields]

    def get_queryset(self, request):
        return super().get_queryset(request).filter(status=CourseFieldChange.STATUS_APPROVED)

    def has_add_permission(self, request):
        return False


@admin.register(RejectedCourseChange)
class RejectedCourseChangeAdmin(admin.ModelAdmin):
    list_display = (
        'course',
        'university',
        'field_name',
        'old_value',
        'proposed_value',
        'confidence',
        'reason',
        'reviewed_by',
        'reviewed_at',
    )
    list_filter = ('university', 'field_name')
    search_fields = ('course__name', 'university__name', 'field_name', 'proposed_value')
    list_select_related = ('course', 'university', 'reviewed_by')
    readonly_fields = [f.name for f in CourseFieldChange._meta.fields]

    def get_queryset(self, request):
        return super().get_queryset(request).filter(status=CourseFieldChange.STATUS_REJECTED)

    def has_add_permission(self, request):
        return False


@admin.register(CourseChangeHistory)
class CourseChangeHistoryAdmin(admin.ModelAdmin):
    list_display = (
        'changed_at',
        'course',
        'university',
        'field_name',
        'old_value',
        'new_value',
        'change_source',
        'confidence',
        'changed_by',
        'is_rolled_back',
    )
    list_filter = ('change_source', 'is_rolled_back', 'university', 'field_name')
    search_fields = ('course__name', 'university__name', 'field_name', 'old_value', 'new_value', 'reason')
    list_select_related = ('course', 'university', 'changed_by', 'rolled_back_by')
    readonly_fields = [f.name for f in CourseChangeHistory._meta.fields]
    actions = ('rollback_selected_changes',)

    def has_add_permission(self, request):
        return False

    @admin.action(description='Rollback selected change(s) to old value')
    def rollback_selected_changes(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        count = rollback_change_history(queryset, actor=request.user)
        self.message_user(
            request,
            f'{count} change(s) rolled back to their previous value.',
            level=messages.SUCCESS,
        )


@admin.register(CourseSyncDraft)
class CourseSyncDraftAdmin(admin.ModelAdmin):
    list_display = (
        'name',
        'program_code',
        'university',
        'degree_level',
        'draft_type',
        'status',
        'tuition_fee',
        'currency',
        'min_ielts_overall',
        'source_link',
        'reviewed_by',
        'updated_at',
    )
    list_filter = ('status', 'draft_type', 'degree_level', 'university')
    search_fields = ('name', 'program_code', 'university__name', 'diff_summary', 'official_source_url')
    list_select_related = ('university', 'target_course', 'reviewed_by', 'sync_run')
    readonly_fields = (
        'sync_run',
        'target_course',
        'diff_summary',
        'extraction_warnings',
        'reviewed_by',
        'reviewed_at',
        'created_at',
        'updated_at',
    )
    actions = ('approve_selected_drafts', 'reject_selected_drafts')

    @admin.display(description='Official Source')
    def source_link(self, obj):
        if not obj.official_source_url:
            return '—'
        return format_html(
            '<a href="{}" target="_blank" rel="noopener noreferrer">Verify Source ↗</a>',
            obj.official_source_url,
        )

    @admin.action(description='Approve selected drafts & publish to website')
    def approve_selected_drafts(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        try:
            approved = approve_sync_drafts(queryset, reviewer=request.user)
        except ValidationError as exc:
            self.message_user(request, f'Approval failed: {exc}', level=messages.ERROR)
            return
        self.message_user(
            request,
            f'{approved} draft(s) approved and published with today’s verification date.',
            level=messages.SUCCESS,
        )

    @admin.action(description='Reject selected drafts (keep existing verified data)')
    def reject_selected_drafts(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        updated = queryset.filter(status=CourseSyncDraft.STATUS_PENDING).update(
            status=CourseSyncDraft.STATUS_REJECTED,
            reviewed_by=request.user,
            reviewed_at=timezone.now(),
        )
        self.message_user(request, f'{updated} pending draft(s) rejected.', level=messages.INFO)


@admin.register(SourceSyncRun)
class SourceSyncRunAdmin(admin.ModelAdmin):
    list_display = (
        'university',
        'trigger_type',
        'status',
        'pages_checked',
        'discovered_count',
        'imported_drafts_count',
        'auto_applied_count',
        'proposed_updates_count',
        'skipped_count',
        'duplicate_count',
        'missing_count',
        'failed_count',
        'started_at',
    )
    list_filter = ('status', 'trigger_type', 'university')
    search_fields = ('university__name', 'catalogue_url_used', 'report_notes')
    readonly_fields = [f.name for f in SourceSyncRun._meta.fields]

    def has_add_permission(self, request):
        return False


@admin.register(FailedWebsiteCheck)
class FailedWebsiteCheckAdmin(admin.ModelAdmin):
    list_display = ('checked_at', 'university', 'outcome', 'http_status', 'source_url', 'message', 'course')
    list_filter = ('outcome', 'university')
    search_fields = ('source_url', 'message', 'university__name', 'course__name')
    list_select_related = ('university', 'course', 'sync_run')
    readonly_fields = [f.name for f in SourceCheckLog._meta.fields]

    def get_queryset(self, request):
        return super().get_queryset(request).filter(
            outcome__in=(
                SourceCheckLog.OUTCOME_FAILED,
                SourceCheckLog.OUTCOME_BLOCKED,
                SourceCheckLog.OUTCOME_MISSING,
            )
        )

    def has_add_permission(self, request):
        return False


@admin.register(SourceCheckLog)
class SourceCheckLogAdmin(admin.ModelAdmin):
    list_display = ('checked_at', 'university', 'outcome', 'http_status', 'source_url', 'course')
    list_filter = ('outcome', 'university')
    search_fields = ('source_url', 'message', 'university__name', 'course__name')
    readonly_fields = [f.name for f in SourceCheckLog._meta.fields]

    def has_add_permission(self, request):
        return False


@admin.register(CountryDiscoveryCoverage)
class CountryDiscoveryCoverageAdmin(admin.ModelAdmin):
    list_display = (
        'country',
        'discovered_university_count',
        'verified_domain_count',
        'universities_with_courses_count',
        'bachelors_universities_count',
        'masters_universities_count',
        'bachelors_courses_count',
        'masters_courses_count',
        'courses_total_count',
        'verified_logos_count',
        'qs_matched_count',
        'courses_with_tuition_count',
        'courses_with_ielts_count',
        'courses_with_pte_count',
        'last_reconciled_at',
    )
    readonly_fields = ('last_reconciled_at',)
    actions = ('reconcile_selected_countries', 'discover_selected_countries_now')

    @admin.action(description='Reconcile discovery coverage stats for selected countries')
    def reconcile_selected_countries(self, request, queryset):
        from .source_adapters import reconcile_country_university_coverage

        for item in queryset.select_related('country'):
            reconcile_country_university_coverage(item.country)
        self.message_user(
            request,
            f'Reconciled discovery coverage for {queryset.count()} country record(s).',
            level=messages.SUCCESS,
        )

    @admin.action(description='Run official university discovery for selected countries')
    def discover_selected_countries_now(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        from .services.university_discovery import UniversityDiscoveryService

        service = UniversityDiscoveryService()
        for item in queryset.select_related('country'):
            job = service.discover_country(item.country)
            self.message_user(
                request,
                f'{item.country.name}: {job.report_notes}',
                level=messages.SUCCESS if job.status == job.STATUS_SUCCESS else messages.WARNING,
            )


@admin.register(UniversityAlias)
class UniversityAliasAdmin(admin.ModelAdmin):
    list_display = ('alias_name', 'university', 'normalized_alias', 'created_at')
    search_fields = ('alias_name', 'university__name')
    list_select_related = ('university',)
    readonly_fields = ('normalized_alias', 'created_at')


@admin.register(DiscoveryJob)
class DiscoveryJobAdmin(admin.ModelAdmin):
    list_display = (
        'country',
        'source_name',
        'status',
        'authoritative_total',
        'created_count',
        'updated_count',
        'duplicate_count',
        'failed_count',
        'started_at',
    )
    list_filter = ('status', 'country')
    search_fields = ('country__name', 'source_name', 'report_notes')
    readonly_fields = [f.name for f in DiscoveryJob._meta.fields]

    def has_add_permission(self, request):
        return False


@admin.register(Campus)
class CampusAdmin(admin.ModelAdmin):
    list_display = ('name', 'university', 'city', 'state_province', 'is_main')
    list_filter = ('is_main', 'university__country')
    search_fields = ('name', 'city', 'state_province', 'university__name')
    list_select_related = ('university', 'university__country')


@admin.register(Scholarship)
class ScholarshipAdmin(admin.ModelAdmin):
    list_display = (
        'name',
        'university',
        'course',
        'amount_or_percentage',
        'min_gpa_cgpa',
        'deadline',
        'verification_date',
        'is_active',
    )
    list_filter = ('is_active', 'university__country', 'university')
    search_fields = ('name', 'university__name', 'course__name', 'eligibility_criteria', 'benefits')
    list_select_related = ('university', 'course')


@admin.register(EligibilityResult)
class EligibilityResultAdmin(admin.ModelAdmin):
    list_display = (
        'student_profile',
        'course',
        'overall_status',
        'academic_status',
        'english_status',
        'scholarship_status',
        'evaluated_at',
    )
    list_filter = ('overall_status', 'academic_status', 'english_status')
    search_fields = ('student_profile__first_name', 'student_profile__last_name', 'course__name')
    readonly_fields = [f.name for f in EligibilityResult._meta.fields]

    def has_add_permission(self, request):
        return False


@admin.register(StudentProfile)
class StudentProfileAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'first_name',
        'last_name',
        'email',
        'ssc_gpa',
        'hsc_gpa',
        'ielts_overall',
        'pte_overall',
        'bachelor_cgpa',
        'bachelor_subject_normalized',
        'updated_at',
    )
    list_filter = ('ssc_passing_year', 'hsc_passing_year', 'bachelor_passing_year')
    search_fields = ('first_name', 'last_name', 'email', 'mobile', 'bachelor_subject_raw', 'bachelor_subject_normalized')
    readonly_fields = ('bachelor_subject_updated_at', 'created_at', 'updated_at')


@admin.register(SubjectTaxonomy)
class SubjectTaxonomyAdmin(admin.ModelAdmin):
    list_display = ('canonical_name', 'discipline', 'parent_discipline', 'is_active', 'display_order')
    list_filter = ('discipline', 'is_active')
    search_fields = ('canonical_name', 'slug', 'abbreviations', 'synonyms')
    prepopulated_fields = {'slug': ('canonical_name',)}


@admin.register(FieldProvenance)
class FieldProvenanceAdmin(admin.ModelAdmin):
    list_display = ('course', 'university', 'field_name', 'confidence_score', 'extraction_method', 'verification_status', 'last_verified_at')
    list_filter = ('field_name', 'extraction_method', 'verification_status')
    search_fields = ('course__name', 'university__name', 'source_url', 'evidence_excerpt')
    readonly_fields = ('created_at', 'updated_at')


@admin.register(CrawlQueueTask)
class CrawlQueueTaskAdmin(admin.ModelAdmin):
    list_display = ('id', 'university', 'country', 'task_type', 'status', 'priority', 'attempts', 'max_attempts', 'next_retry_at', 'updated_at')
    list_filter = ('status', 'task_type', 'country')
    search_fields = ('university__name', 'country__name', 'last_error')
    readonly_fields = ('created_at', 'updated_at', 'started_at', 'finished_at')
    actions = ['requeue_failed_tasks']

    @admin.action(description='Resume / re-queue selected failed or blocked tasks')
    def requeue_failed_tasks(self, request, queryset):
        updated = queryset.update(
            status=CrawlQueueTask.STATUS_PENDING,
            next_retry_at=timezone.now(),
            last_error='',
        )
        self.message_user(request, f'Re-queued {updated} crawl queue task(s) for retry.')


@admin.register(OfficialSource)
class OfficialSourceAdmin(admin.ModelAdmin):
    list_display = ('university', 'source_type', 'source_url', 'http_status', 'verification_status', 'last_checked_at')
    list_filter = ('source_type', 'verification_status', 'http_status')
    search_fields = ('university__name', 'source_url', 'page_title')


@admin.register(SynchronizationJob)
class SynchronizationJobAdmin(admin.ModelAdmin):
    list_display = ('university', 'synchronization_type', 'change_detected', 'changed_fields', 'processing_status', 'started_at')
    list_filter = ('change_detected', 'processing_status', 'synchronization_type')
    search_fields = ('university__name', 'changed_fields', 'error_message')
    readonly_fields = [f.name for f in SynchronizationJob._meta.fields]


@admin.register(UniversityRanking)
class UniversityRankingAdmin(admin.ModelAdmin):
    list_display = ('university', 'ranking_provider', 'ranking_edition', 'rank_display_value', 'world_rank', 'ranking_status', 'last_verified_at')
    list_filter = ('ranking_provider', 'ranking_edition', 'ranking_status')
    search_fields = ('university__name', 'rank_display_value')


@admin.register(AcademicRequirement)
class AcademicRequirementAdmin(admin.ModelAdmin):
    list_display = ('course', 'applicant_country', 'qualification_level', 'minimum_gpa', 'maximum_gpa_scale', 'verification_status')
    list_filter = ('applicant_country', 'qualification_level', 'verification_status')
    search_fields = ('course__name', 'supporting_text')


@admin.register(EnglishRequirement)
class EnglishRequirementAdmin(admin.ModelAdmin):
    list_display = ('course', 'university', 'test_type', 'minimum_overall_score', 'verification_status')
    list_filter = ('test_type', 'verification_status')
    search_fields = ('course__name', 'university__name', 'supporting_text')


@admin.register(MoiPolicy)
class MoiPolicyAdmin(admin.ModelAdmin):
    list_display = ('university', 'course', 'accepted', 'applicant_country', 'verification_status')
    list_filter = ('accepted', 'applicant_country', 'verification_status')
    search_fields = ('university__name', 'course__name', 'conditions')


@admin.register(TuitionFee)
class TuitionFeeAdmin(admin.ModelAdmin):
    list_display = ('course', 'applicant_category', 'currency', 'annual_fee', 'fee_type', 'academic_year', 'verification_status')
    list_filter = ('currency', 'fee_type', 'academic_year')
    search_fields = ('course__name', 'supporting_text')


@admin.register(CourseIntake)
class CourseIntakeAdmin(admin.ModelAdmin):
    list_display = ('course', 'intake_name', 'application_deadline', 'duration_value', 'is_expired', 'verification_status')
    list_filter = ('is_expired', 'verification_status')
    search_fields = ('course__name', 'intake_name')


@admin.register(Faculty)
class FacultyAdmin(admin.ModelAdmin):
    list_display = ('faculty_name', 'department_name', 'university')
    search_fields = ('faculty_name', 'department_name', 'university__name')


@admin.register(UniversityAdmissionPolicy)
class UniversityAdmissionPolicyAdmin(admin.ModelAdmin):
    list_display = (
        'university',
        'policy_type',
        'policy_scope',
        'degree_level',
        'applicant_country',
        'affected_courses_count',
        'min_hsc_gpa',
        'min_bachelor_cgpa',
        'min_ielts_overall',
        'teaching_language',
        'verification_status',
        'is_locked',
    )
    list_filter = ('policy_type', 'policy_scope', 'degree_level', 'applicant_country', 'verification_status', 'is_locked')
    search_fields = ('university__name', 'faculty_name', 'supporting_text', 'official_source_url')
    readonly_fields = ('created_at', 'updated_at')

    @admin.display(description='Affected Courses')
    def affected_courses_count(self, obj):
        qs = obj.university.courses.filter(is_active=True, is_approved=True, is_duplicate_merged=False)
        if obj.degree_level and obj.degree_level != UniversityAdmissionPolicy.DEGREE_ALL:
            qs = qs.filter(degree_level=obj.degree_level)
        return qs.count()
