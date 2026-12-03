from django.contrib import admin

from .models import Country, Course, StudentProfile, University


admin.site.site_header = 'StudyPath BD Administration'
admin.site.site_title = 'StudyPath BD Admin'
admin.site.index_title = 'Manage Countries, Universities, Programs & Profiles'


class CourseInline(admin.StackedInline):
    model = Course
    extra = 0
    fields = (
        ('name', 'degree_level'),
        ('duration', 'intake'),
        ('tuition_fee', 'currency', 'tuition_academic_year'),
        ('min_gpa_cgpa', 'grading_scale'),
        ('min_ielts_overall', 'min_ielts_listening', 'min_ielts_reading', 'min_ielts_writing', 'min_ielts_speaking'),
        'academic_background_requirements',
        'scholarship_details',
        ('official_source_url', 'verification_date'),
        ('is_demo', 'is_active'),
    )


@admin.register(Country)
class CountryAdmin(admin.ModelAdmin):
    list_display = ('display_order', 'flag_emoji', 'name', 'display_name', 'is_active')
    list_display_links = ('name',)
    list_editable = ('display_order', 'is_active')
    prepopulated_fields = {'slug': ('name',)}
    search_fields = ('name', 'display_name')


@admin.register(University)
class UniversityAdmin(admin.ModelAdmin):
    list_display = (
        'name',
        'country',
        'campus_location',
        'qs_ranking',
        'qs_ranking_year',
        'last_verified_date',
        'is_demo',
        'is_active',
    )
    list_filter = ('country', 'is_demo', 'is_active', 'qs_ranking_year')
    search_fields = ('name', 'campus_location', 'country__name')
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('created_at', 'updated_at')
    inlines = [CourseInline]
    fieldsets = (
        ('University Information', {
            'fields': ('country', 'name', 'slug', 'campus_location', 'official_website'),
        }),
        ('QS Ranking & Verification', {
            'fields': ('qs_ranking', 'qs_ranking_year', 'last_verified_date', 'is_demo', 'is_active'),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )


@admin.register(Course)
class CourseAdmin(admin.ModelAdmin):
    list_display = (
        'name',
        'university',
        'degree_level',
        'tuition_fee',
        'currency',
        'min_ielts_overall',
        'verification_date',
        'is_demo',
        'is_active',
    )
    list_filter = ('degree_level', 'university__country', 'is_demo', 'is_active')
    search_fields = ('name', 'university__name', 'academic_background_requirements')
    readonly_fields = ('created_at', 'updated_at')
    fieldsets = (
        ('Program Basics', {
            'fields': ('university', 'name', 'degree_level', 'duration', 'intake'),
        }),
        ('Tuition & Scholarships', {
            'fields': ('tuition_fee', 'currency', 'tuition_academic_year', 'scholarship_details'),
        }),
        ('Admission Requirements (Leave blank if unknown)', {
            'fields': (
                ('min_gpa_cgpa', 'grading_scale'),
                'min_ielts_overall',
                ('min_ielts_listening', 'min_ielts_reading', 'min_ielts_writing', 'min_ielts_speaking'),
                'academic_background_requirements',
            ),
        }),
        ('Source & Verification', {
            'fields': ('official_source_url', 'verification_date', 'is_demo', 'is_active'),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )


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
        'bachelor_cgpa',
        'updated_at',
    )
    list_filter = ('ssc_passing_year', 'hsc_passing_year', 'bachelor_passing_year')
    search_fields = ('first_name', 'last_name', 'email', 'mobile')
    readonly_fields = ('created_at', 'updated_at')
