from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.db.models import Q
from django.utils.text import slugify


phone_validator = RegexValidator(
    regex=r'^[0-9+\(\)\- ]{8,20}$',
    message='Enter a valid mobile number (8 to 20 characters using digits, +, -, spaces, or parentheses).',
)


def validate_ielts_half_step(value):
    """Ensure IELTS overall or band score is in 0.5 increments (e.g., 6.0, 6.5)."""
    if value is not None and (value * Decimal('2')) % 1 != 0:
        raise ValidationError('IELTS score must be in 0.5 increments (e.g. 6.0 or 6.5).')


POLICY_AUTO_UPDATE = 'AUTO_UPDATE'
POLICY_REQUIRE_APPROVAL = 'REQUIRE_APPROVAL'
POLICY_LOCKED = 'LOCKED'

UPDATE_POLICY_CHOICES = [
    (POLICY_AUTO_UPDATE, 'AUTO_UPDATE — Apply high-confidence official changes automatically'),
    (POLICY_REQUIRE_APPROVAL, 'REQUIRE_APPROVAL — Store proposed changes for admin approval'),
    (POLICY_LOCKED, 'LOCKED — Never overwrite via automatic website sync'),
]

UPDATE_POLICY_OVERRIDE_CHOICES = [
    ('', 'Inherit from parent / global setting'),
    *UPDATE_POLICY_CHOICES,
]

SYNCABLE_COURSE_FIELDS = [
    ('name', 'Course Name'),
    ('program_code', 'Official Program Code'),
    ('degree_level', 'Degree Level'),
    ('duration', 'Duration'),
    ('campus', 'Campus'),
    ('intake', 'Intakes'),
    ('tuition_fee', 'International Tuition Fee'),
    ('currency', 'Currency'),
    ('tuition_academic_year', 'Tuition Academic Year'),
    ('tuition_fee_period', 'Fee Period'),
    ('min_ielts_overall', 'IELTS Overall'),
    ('min_ielts_listening', 'IELTS Listening'),
    ('min_ielts_reading', 'IELTS Reading'),
    ('min_ielts_writing', 'IELTS Writing'),
    ('min_ielts_speaking', 'IELTS Speaking'),
    ('min_gpa_cgpa', 'Minimum GPA / CGPA'),
    ('grading_scale', 'Grading Scale'),
    ('academic_background_requirements', 'Academic Background Requirements'),
    ('scholarship_details', 'Scholarships & Conditions'),
    ('official_source_url', 'Official Source URL'),
]


class Country(models.Model):
    """Supported study destination country."""

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=120, unique=True)
    display_name = models.CharField(
        max_length=100,
        blank=True,
        default='',
        help_text='Optional short label for destination cards (e.g. UK for United Kingdom).',
    )
    flag_emoji = models.CharField(max_length=16, blank=True, default='')
    display_order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['display_order', 'name']
        verbose_name_plural = 'Countries'

    @property
    def short_label(self):
        return self.display_name or self.name

    def __str__(self):
        return self.name


class SyncSettings(models.Model):
    """Global university synchronization defaults and schedule configuration."""

    default_update_policy = models.CharField(
        max_length=20,
        choices=UPDATE_POLICY_CHOICES,
        default=POLICY_REQUIRE_APPROVAL,
        help_text='Global fallback update rule when no field, course, or university rule applies.',
    )
    daily_sync_enabled = models.BooleanField(
        default=False,
        help_text='Master switch for daily scheduled synchronization runs.',
    )
    daily_sync_hour = models.PositiveSmallIntegerField(
        default=2,
        validators=[MinValueValidator(0), MaxValueValidator(23)],
        help_text='Configured local hour (0-23) for scheduled daily sync runs.',
    )
    sync_interval_hours = models.PositiveSmallIntegerField(
        default=24,
        validators=[MinValueValidator(1), MaxValueValidator(168)],
        help_text='Minimum interval in hours between scheduled checks.',
    )
    default_max_pages_per_run = models.PositiveSmallIntegerField(
        default=30,
        validators=[MinValueValidator(1), MaxValueValidator(300)],
    )
    request_delay_ms = models.PositiveSmallIntegerField(
        default=300,
        validators=[MinValueValidator(0), MaxValueValidator(10000)],
        help_text='Polite delay in milliseconds between live HTTP requests.',
    )
    high_confidence_threshold = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=Decimal('0.85'),
        validators=[MinValueValidator(Decimal('0.50')), MaxValueValidator(Decimal('1.00'))],
        help_text='Minimum extraction confidence (0.50-1.00) required for AUTO_UPDATE.',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'University Sync Settings'
        verbose_name_plural = 'University Sync Settings'

    @classmethod
    def get_solo(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return f'Global Sync Settings ({self.default_update_policy})'


class University(models.Model):
    """University profile linked to a Country."""

    country = models.ForeignKey(
        Country,
        on_delete=models.CASCADE,
        related_name='universities',
    )
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True, blank=True)
    campus_location = models.CharField(
        max_length=255,
        blank=True,
        default='',
        help_text='Main campus city/location (optional when first adding a university).',
    )
    official_website = models.URLField(blank=True, default='')
    course_catalogue_url = models.URLField(
        blank=True,
        default='',
        help_text='Optional Course Catalogue URL. Leave blank to auto-discover from official website navigation.',
    )
    sync_update_policy = models.CharField(
        max_length=20,
        choices=UPDATE_POLICY_OVERRIDE_CHOICES,
        blank=True,
        default='',
        help_text='University-level update policy (overrides global default unless overridden by course/field).',
    )
    auto_sync_enabled = models.BooleanField(
        default=False,
        help_text='Include this university in the daily scheduled source check.',
    )
    last_sync_at = models.DateTimeField(null=True, blank=True)
    last_sync_status = models.CharField(max_length=32, blank=True, default='')

    qs_ranking = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        verbose_name='QS ranking',
    )
    qs_ranking_year = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(2000), MaxValueValidator(2035)],
        verbose_name='QS ranking year',
    )
    last_verified_date = models.DateField(null=True, blank=True)
    is_demo = models.BooleanField(
        default=True,
        help_text='Indicates a clearly labeled demonstration record for testing.',
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name_plural = 'Universities'
        constraints = [
            models.UniqueConstraint(
                fields=['country', 'name'],
                name='unique_university_per_country',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.slug and self.name:
            base_slug = slugify(self.name)[:240] or 'university'
            candidate = base_slug
            counter = 2
            while University.objects.filter(slug=candidate).exclude(pk=self.pk).exists():
                candidate = f'{base_slug}-{counter}'
                counter += 1
            self.slug = candidate
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.name} ({self.country.short_label})'


class RequirementTemplate(models.Model):
    """Reusable verified admission requirement template for courses that share identical criteria."""

    DEGREE_BACHELORS = 'bachelors'
    DEGREE_MASTERS = 'masters'
    DEGREE_LEVEL_CHOICES = [
        (DEGREE_BACHELORS, "Bachelor's"),
        (DEGREE_MASTERS, "Master's"),
    ]

    name = models.CharField(max_length=150, unique=True)
    degree_level = models.CharField(max_length=20, choices=DEGREE_LEVEL_CHOICES)

    min_ielts_overall = models.DecimalField(
        max_digits=2,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal('0.0')),
            MaxValueValidator(Decimal('9.0')),
            validate_ielts_half_step,
        ],
        verbose_name='Minimum IELTS overall',
    )
    min_ielts_listening = models.DecimalField(
        max_digits=2,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal('0.0')),
            MaxValueValidator(Decimal('9.0')),
            validate_ielts_half_step,
        ],
        verbose_name='Minimum IELTS listening',
    )
    min_ielts_reading = models.DecimalField(
        max_digits=2,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal('0.0')),
            MaxValueValidator(Decimal('9.0')),
            validate_ielts_half_step,
        ],
        verbose_name='Minimum IELTS reading',
    )
    min_ielts_writing = models.DecimalField(
        max_digits=2,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal('0.0')),
            MaxValueValidator(Decimal('9.0')),
            validate_ielts_half_step,
        ],
        verbose_name='Minimum IELTS writing',
    )
    min_ielts_speaking = models.DecimalField(
        max_digits=2,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal('0.0')),
            MaxValueValidator(Decimal('9.0')),
            validate_ielts_half_step,
        ],
        verbose_name='Minimum IELTS speaking',
    )

    min_gpa_cgpa = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
        verbose_name='Minimum GPA / CGPA',
    )
    grading_scale = models.CharField(
        max_length=60,
        blank=True,
        default='',
        help_text='Scale for minimum GPA/CGPA, e.g. out of 5.00 (HSC) or out of 4.00 (Bachelor).',
    )
    academic_background_requirements = models.TextField(
        blank=True,
        default='',
        help_text='Verified subject or prior degree requirements shared by matching programs.',
    )
    official_source_url = models.URLField(blank=True, default='')
    verification_date = models.DateField(null=True, blank=True)
    notes = models.TextField(
        blank=True,
        default='',
        help_text='Document why courses share this template and when it was verified.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['degree_level', 'name']
        verbose_name = 'Requirement Template'
        verbose_name_plural = 'Requirement Templates'

    def __str__(self):
        return f'{self.name} ({self.get_degree_level_display()})'


class Course(models.Model):
    """Degree course / program offered by a University."""

    DEGREE_BACHELORS = 'bachelors'
    DEGREE_MASTERS = 'masters'
    DEGREE_LEVEL_CHOICES = [
        (DEGREE_BACHELORS, "Bachelor's"),
        (DEGREE_MASTERS, "Master's"),
    ]

    university = models.ForeignKey(
        University,
        on_delete=models.CASCADE,
        related_name='courses',
    )
    name = models.CharField(max_length=255, verbose_name='Course name')
    program_code = models.CharField(
        max_length=64,
        blank=True,
        default='',
        help_text='Optional official program/CRICOS/UCAS code to distinguish similar course names.',
    )
    degree_level = models.CharField(max_length=20, choices=DEGREE_LEVEL_CHOICES)

    tuition_fee = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
    )
    currency = models.CharField(
        max_length=10,
        blank=True,
        default='',
        help_text='Currency code, e.g. AUD, GBP, CAD, NZD, MYR, KRW.',
    )
    tuition_academic_year = models.CharField(
        max_length=32,
        blank=True,
        default='',
        help_text='Academic year for tuition fee, e.g. 2026 or 2026-2027.',
    )
    tuition_fee_period = models.CharField(
        max_length=40,
        blank=True,
        default='',
        help_text='Fee period, e.g. per year, first year, per semester.',
    )
    duration = models.CharField(
        max_length=100,
        blank=True,
        default='',
        help_text='Program duration, e.g. 3 years full-time.',
    )
    campus = models.CharField(
        max_length=255,
        blank=True,
        default='',
        help_text='Course-specific campus if different from university default.',
    )
    intake = models.CharField(
        max_length=120,
        blank=True,
        default='',
        help_text='Available intake periods, e.g. February / July.',
    )

    min_ielts_overall = models.DecimalField(
        max_digits=2,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal('0.0')),
            MaxValueValidator(Decimal('9.0')),
            validate_ielts_half_step,
        ],
        verbose_name='Minimum IELTS overall',
    )
    min_ielts_listening = models.DecimalField(
        max_digits=2,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal('0.0')),
            MaxValueValidator(Decimal('9.0')),
            validate_ielts_half_step,
        ],
        verbose_name='Minimum IELTS listening',
    )
    min_ielts_reading = models.DecimalField(
        max_digits=2,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal('0.0')),
            MaxValueValidator(Decimal('9.0')),
            validate_ielts_half_step,
        ],
        verbose_name='Minimum IELTS reading',
    )
    min_ielts_writing = models.DecimalField(
        max_digits=2,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal('0.0')),
            MaxValueValidator(Decimal('9.0')),
            validate_ielts_half_step,
        ],
        verbose_name='Minimum IELTS writing',
    )
    min_ielts_speaking = models.DecimalField(
        max_digits=2,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal('0.0')),
            MaxValueValidator(Decimal('9.0')),
            validate_ielts_half_step,
        ],
        verbose_name='Minimum IELTS speaking',
    )

    min_gpa_cgpa = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
        verbose_name='Minimum GPA / CGPA',
    )
    grading_scale = models.CharField(
        max_length=60,
        blank=True,
        default='',
        help_text='Scale for minimum GPA/CGPA, e.g. out of 5.00 (HSC) or out of 4.00 (Bachelor).',
    )
    academic_background_requirements = models.TextField(
        blank=True,
        default='',
        help_text='Subject or prior degree requirements (leave blank if not verified).',
    )
    scholarship_details = models.TextField(
        blank=True,
        default='',
        help_text='Scholarship opportunities and conditions (leave blank if not verified).',
    )
    official_source_url = models.URLField(blank=True, default='')
    verification_date = models.DateField(null=True, blank=True)

    requirement_template = models.ForeignKey(
        RequirementTemplate,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='courses',
        help_text='Optional template reference. Only assign when requirements match identically.',
    )

    sync_update_policy = models.CharField(
        max_length=20,
        choices=UPDATE_POLICY_OVERRIDE_CHOICES,
        blank=True,
        default='',
        help_text='Course-level update policy (overrides university/global default unless overridden per field).',
    )
    is_approved = models.BooleanField(
        default=True,
        help_text='Only approved courses are shown to students on the website.',
    )
    source_check_missing = models.BooleanField(
        default=False,
        help_text='Marked True if daily sync could not find the source page; record is preserved.',
    )
    last_checked_at = models.DateTimeField(null=True, blank=True)

    is_demo = models.BooleanField(
        default=True,
        help_text='Indicates a clearly labeled demonstration record for testing.',
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['degree_level', 'name']
        verbose_name = 'Course / Program'
        verbose_name_plural = 'Courses / Programs'
        constraints = [
            models.UniqueConstraint(
                fields=['university', 'degree_level', 'program_code'],
                condition=~Q(program_code=''),
                name='unique_course_program_code_per_uni_level',
            ),
            models.UniqueConstraint(
                fields=['university', 'degree_level', 'name'],
                condition=Q(program_code=''),
                name='unique_course_name_per_uni_level_no_code',
            ),
        ]

    def clean(self):
        super().clean()
        self.name = (self.name or '').strip()
        self.program_code = (self.program_code or '').strip()
        self.currency = (self.currency or '').strip().upper()
        errors = {}

        if self.requirement_template and self.degree_level:
            if self.requirement_template.degree_level != self.degree_level:
                errors['requirement_template'] = (
                    'Requirement template degree level must match the course degree level.'
                )

        if self.university_id and self.degree_level:
            qs = Course.objects.filter(
                university_id=self.university_id,
                degree_level=self.degree_level,
            )
            if self.pk:
                qs = qs.exclude(pk=self.pk)

            if self.program_code:
                if qs.filter(program_code__iexact=self.program_code).exists():
                    errors['program_code'] = (
                        'A course with this program code already exists for this university and degree level.'
                    )
            elif self.name:
                if qs.filter(program_code='', name__iexact=self.name).exists():
                    errors['name'] = (
                        'A course with this exact name already exists for this university and degree level. '
                        'Provide a distinct official program code if this is a separate program.'
                    )

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        code_suffix = f' [{self.program_code}]' if self.program_code else ''
        return f'{self.name}{code_suffix} — {self.university.name}'


class FieldSyncPolicy(models.Model):
    """
    Field-level sync rule with precedence:
    course+field > course default > university+field > university default > global+field > global default.
    """

    university = models.ForeignKey(
        University,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='field_sync_policies',
        help_text='Set for a university-wide field rule (or leave both University and Course blank for a global field rule).',
    )
    course = models.ForeignKey(
        Course,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='field_sync_policies',
        help_text='Set for a course-specific field rule (highest precedence).',
    )
    field_name = models.CharField(max_length=64, choices=SYNCABLE_COURSE_FIELDS)
    policy = models.CharField(max_length=20, choices=UPDATE_POLICY_CHOICES)
    notes = models.CharField(max_length=255, blank=True, default='')
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='updated_field_policies',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['field_name', 'university__name', 'course__name']
        verbose_name = 'Field Sync Policy'
        verbose_name_plural = 'Field Sync Policies'
        constraints = [
            models.UniqueConstraint(
                fields=['field_name'],
                condition=Q(university__isnull=True, course__isnull=True),
                name='unique_global_field_sync_policy',
            ),
            models.UniqueConstraint(
                fields=['university', 'field_name'],
                condition=Q(university__isnull=False, course__isnull=True),
                name='unique_university_field_sync_policy',
            ),
            models.UniqueConstraint(
                fields=['course', 'field_name'],
                condition=Q(course__isnull=False),
                name='unique_course_field_sync_policy',
            ),
        ]

    @property
    def scope_label(self):
        if self.course_id:
            return f'Course: {self.course.name}'
        if self.university_id:
            return f'University: {self.university.name}'
        return 'Global Field Default'

    def clean(self):
        super().clean()
        if self.course_id and self.university_id and self.course.university_id != self.university_id:
            raise ValidationError({'course': 'Selected course must belong to the selected university.'})
        if self.course_id and not self.university_id:
            self.university_id = self.course.university_id

    def __str__(self):
        return f'{self.scope_label} | {self.get_field_name_display()} -> {self.policy}'


class LockedFieldPolicy(FieldSyncPolicy):
    """Proxy model providing a dedicated Locked Fields view in Django Admin."""

    class Meta:
        proxy = True
        verbose_name = 'Locked Field'
        verbose_name_plural = 'Locked Fields'


class SourceSyncRun(models.Model):
    """Audit summary of one discovery or daily source synchronization run."""

    TRIGGER_MANUAL = 'manual_admin'
    TRIGGER_DAILY = 'daily_command'
    TRIGGER_CHOICES = [
        (TRIGGER_MANUAL, 'Manual Admin Sync'),
        (TRIGGER_DAILY, 'Daily Scheduled Command'),
    ]

    STATUS_SUCCESS = 'success'
    STATUS_PARTIAL = 'partial'
    STATUS_BLOCKED = 'blocked'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_SUCCESS, 'Success'),
        (STATUS_PARTIAL, 'Partial (Some Failures/Blocked)'),
        (STATUS_BLOCKED, 'Blocked by Site Restrictions'),
        (STATUS_FAILED, 'Failed'),
    ]

    university = models.ForeignKey(
        University,
        on_delete=models.CASCADE,
        related_name='sync_runs',
    )
    trigger_type = models.CharField(max_length=24, choices=TRIGGER_CHOICES, default=TRIGGER_MANUAL)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='university_sync_runs',
    )
    catalogue_url_used = models.URLField(blank=True, default='')
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=STATUS_SUCCESS)

    pages_checked = models.PositiveIntegerField(default=0)
    discovered_count = models.PositiveIntegerField(default=0)
    imported_drafts_count = models.PositiveIntegerField(default=0)
    proposed_updates_count = models.PositiveIntegerField(default=0)
    auto_applied_count = models.PositiveIntegerField(default=0)
    skipped_count = models.PositiveIntegerField(default=0)
    duplicate_count = models.PositiveIntegerField(default=0)
    missing_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)

    report_notes = models.TextField(blank=True, default='')
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at']
        verbose_name = 'Source Sync Run'
        verbose_name_plural = 'Source Sync Runs'

    def __str__(self):
        return f'{self.university.name} ({self.get_status_display()} @ {self.started_at:%Y-%m-%d %H:%M})'


class CourseSyncDraft(models.Model):
    """Reviewable draft for a newly discovered course or a proposed update to an approved course."""

    TYPE_NEW_PROGRAM = 'new_program'
    TYPE_PROPOSED_UPDATE = 'proposed_update'
    DRAFT_TYPE_CHOICES = [
        (TYPE_NEW_PROGRAM, 'New Program Discovery'),
        (TYPE_PROPOSED_UPDATE, 'Proposed Update to Existing Course'),
    ]

    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending Review'),
        (STATUS_APPROVED, 'Approved & Applied'),
        (STATUS_REJECTED, 'Rejected'),
    ]

    university = models.ForeignKey(
        University,
        on_delete=models.CASCADE,
        related_name='course_sync_drafts',
    )
    sync_run = models.ForeignKey(
        SourceSyncRun,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='drafts',
    )
    target_course = models.ForeignKey(
        Course,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='sync_drafts',
        help_text='Linked Course record (draft course for new discovery, or existing course for proposed update).',
    )
    draft_type = models.CharField(max_length=24, choices=DRAFT_TYPE_CHOICES)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)

    name = models.CharField(max_length=255)
    program_code = models.CharField(max_length=64, blank=True, default='')
    degree_level = models.CharField(max_length=20, choices=Course.DEGREE_LEVEL_CHOICES)
    tuition_fee = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=10, blank=True, default='')
    tuition_academic_year = models.CharField(max_length=32, blank=True, default='')
    tuition_fee_period = models.CharField(max_length=40, blank=True, default='')
    duration = models.CharField(max_length=100, blank=True, default='')
    campus = models.CharField(max_length=255, blank=True, default='')
    intake = models.CharField(max_length=120, blank=True, default='')
    min_ielts_overall = models.DecimalField(max_digits=2, decimal_places=1, null=True, blank=True)
    min_ielts_listening = models.DecimalField(max_digits=2, decimal_places=1, null=True, blank=True)
    min_ielts_reading = models.DecimalField(max_digits=2, decimal_places=1, null=True, blank=True)
    min_ielts_writing = models.DecimalField(max_digits=2, decimal_places=1, null=True, blank=True)
    min_ielts_speaking = models.DecimalField(max_digits=2, decimal_places=1, null=True, blank=True)
    min_gpa_cgpa = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    grading_scale = models.CharField(max_length=60, blank=True, default='')
    academic_background_requirements = models.TextField(blank=True, default='')
    scholarship_details = models.TextField(blank=True, default='')
    official_source_url = models.URLField(blank=True, default='')

    diff_summary = models.TextField(
        blank=True,
        default='',
        help_text='Human-readable summary of proposed field changes compared to existing course.',
    )
    extraction_warnings = models.TextField(blank=True, default='')
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='reviewed_course_drafts',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['status', '-updated_at']
        verbose_name = 'Course Sync Draft'
        verbose_name_plural = 'Course Sync Drafts (New Program Queue)'

    def __str__(self):
        return f'[{self.get_status_display()}] {self.name} — {self.university.name}'


class CourseFieldChange(models.Model):
    """Per-field proposed, approved, auto-updated, or rejected change detected from an official source."""

    STATUS_PENDING = 'pending'
    STATUS_APPROVED = 'approved'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending Approval'),
        (STATUS_APPROVED, 'Approved / Applied'),
        (STATUS_REJECTED, 'Rejected'),
    ]

    university = models.ForeignKey(
        University,
        on_delete=models.CASCADE,
        related_name='field_changes',
    )
    course = models.ForeignKey(
        Course,
        on_delete=models.CASCADE,
        related_name='field_changes',
    )
    sync_run = models.ForeignKey(
        SourceSyncRun,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='field_changes',
    )
    field_name = models.CharField(max_length=64, choices=SYNCABLE_COURSE_FIELDS)
    old_value = models.TextField(blank=True, default='')
    proposed_value = models.TextField(blank=True, default='')
    source_url = models.URLField(max_length=500, blank=True, default='')
    confidence = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=Decimal('0.80'),
        validators=[MinValueValidator(Decimal('0.00')), MaxValueValidator(Decimal('1.00'))],
    )
    reason = models.CharField(max_length=255, blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    applied_automatically = models.BooleanField(default=False)

    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='reviewed_field_changes',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    detected_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-detected_at']
        verbose_name = 'Course Field Update'
        verbose_name_plural = 'Course Field Updates'

    def __str__(self):
        return f'{self.course.name} | {self.field_name}: {self.old_value or "(blank)"} -> {self.proposed_value}'


class PendingCourseChange(CourseFieldChange):
    class Meta:
        proxy = True
        verbose_name = 'Pending Update'
        verbose_name_plural = 'Pending Updates'


class ApprovedCourseChange(CourseFieldChange):
    class Meta:
        proxy = True
        verbose_name = 'Approved Update'
        verbose_name_plural = 'Approved Updates'


class RejectedCourseChange(CourseFieldChange):
    class Meta:
        proxy = True
        verbose_name = 'Rejected Update'
        verbose_name_plural = 'Rejected Updates'


class CourseChangeHistory(models.Model):
    """Immutable audit log of applied changes to Course records with rollback support."""

    SOURCE_AUTO_UPDATE = 'auto_update'
    SOURCE_APPROVAL = 'approval'
    SOURCE_MANUAL_ADMIN = 'manual_admin'
    SOURCE_CSV_IMPORT = 'csv_import'
    SOURCE_ROLLBACK = 'rollback'
    CHANGE_SOURCE_CHOICES = [
        (SOURCE_AUTO_UPDATE, 'Automatic High-Confidence Update'),
        (SOURCE_APPROVAL, 'Administrator Approval'),
        (SOURCE_MANUAL_ADMIN, 'Manual Edit (Django Admin)'),
        (SOURCE_CSV_IMPORT, 'Bulk CSV Import / Update'),
        (SOURCE_ROLLBACK, 'Administrator Rollback'),
    ]

    university = models.ForeignKey(
        University,
        on_delete=models.CASCADE,
        related_name='change_history',
    )
    course = models.ForeignKey(
        Course,
        on_delete=models.CASCADE,
        related_name='change_history',
    )
    field_name = models.CharField(max_length=64, choices=SYNCABLE_COURSE_FIELDS)
    old_value = models.TextField(blank=True, default='')
    new_value = models.TextField(blank=True, default='')
    change_source = models.CharField(max_length=24, choices=CHANGE_SOURCE_CHOICES)
    source_url = models.URLField(max_length=500, blank=True, default='')
    confidence = models.DecimalField(max_digits=3, decimal_places=2, null=True, blank=True)
    reason = models.CharField(max_length=255, blank=True, default='')
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='course_changes_made',
    )
    changed_at = models.DateTimeField(auto_now_add=True)
    is_rolled_back = models.BooleanField(default=False)
    rolled_back_at = models.DateTimeField(null=True, blank=True)
    rolled_back_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='course_changes_rolled_back',
    )

    class Meta:
        ordering = ['-changed_at']
        verbose_name = 'Data Change History'
        verbose_name_plural = 'Data Change History'

    def __str__(self):
        return f'{self.course.name} | {self.field_name}: {self.old_value or "(blank)"} -> {self.new_value}'


class SourceCheckLog(models.Model):
    """Per-URL log entry for source checks, skipped pages, detected changes, and errors."""

    OUTCOME_DRAFT_CREATED = 'draft_created'
    OUTCOME_UPDATE_PROPOSED = 'update_proposed'
    OUTCOME_AUTO_UPDATED = 'auto_updated'
    OUTCOME_UNCHANGED = 'unchanged'
    OUTCOME_SKIPPED = 'skipped_non_degree'
    OUTCOME_DUPLICATE = 'duplicate'
    OUTCOME_MISSING = 'missing'
    OUTCOME_BLOCKED = 'blocked'
    OUTCOME_FAILED = 'failed'
    OUTCOME_CHOICES = [
        (OUTCOME_DRAFT_CREATED, 'New Draft Created'),
        (OUTCOME_UPDATE_PROPOSED, 'Update Proposed (Pending Approval)'),
        (OUTCOME_AUTO_UPDATED, 'Auto-Updated (High Confidence)'),
        (OUTCOME_UNCHANGED, 'Unchanged'),
        (OUTCOME_SKIPPED, 'Skipped (Non-Degree / Study Area / Major / Unit)'),
        (OUTCOME_DUPLICATE, 'Duplicate Skipped'),
        (OUTCOME_MISSING, 'Source Page Missing (Preserved Record)'),
        (OUTCOME_BLOCKED, 'Blocked (robots.txt / Auth / CAPTCHA / SSRF)'),
        (OUTCOME_FAILED, 'Fetch / Parse Failed'),
    ]

    sync_run = models.ForeignKey(
        SourceSyncRun,
        on_delete=models.CASCADE,
        related_name='logs',
    )
    university = models.ForeignKey(
        University,
        on_delete=models.CASCADE,
        related_name='source_check_logs',
    )
    course = models.ForeignKey(
        Course,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='source_check_logs',
    )
    source_url = models.URLField(max_length=500)
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    outcome = models.CharField(max_length=32, choices=OUTCOME_CHOICES)
    message = models.TextField(blank=True, default='')
    checked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-checked_at']
        verbose_name = 'Source Check Log'
        verbose_name_plural = 'Source Check Logs'

    def __str__(self):
        return f'{self.get_outcome_display()}: {self.source_url}'


class FailedWebsiteCheck(SourceCheckLog):
    """Proxy model providing a dedicated Failed Website Checks view in Django Admin."""

    class Meta:
        proxy = True
        verbose_name = 'Failed Website Check'
        verbose_name_plural = 'Failed Website Checks'


class StudentProfile(models.Model):
    """Stores a student's academic profile for session-scoped StudyPath exploration."""

    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)
    mobile = models.CharField(max_length=20, validators=[phone_validator])
    email = models.EmailField(max_length=254)

    ssc_gpa = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.00')), MaxValueValidator(Decimal('5.00'))],
    )
    ssc_passing_year = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1980), MaxValueValidator(2035)],
    )

    hsc_gpa = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.00')), MaxValueValidator(Decimal('5.00'))],
    )
    hsc_passing_year = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1980), MaxValueValidator(2035)],
    )

    bachelor_cgpa = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00')), MaxValueValidator(Decimal('4.00'))],
    )
    bachelor_passing_year = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1980), MaxValueValidator(2035)],
    )

    ielts_overall = models.DecimalField(
        max_digits=2,
        decimal_places=1,
        validators=[
            MinValueValidator(Decimal('0.0')),
            MaxValueValidator(Decimal('9.0')),
            validate_ielts_half_step,
        ],
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    @property
    def full_name(self):
        return f'{self.first_name} {self.last_name}'.strip()

    @property
    def study_level(self):
        if self.bachelor_cgpa is not None and self.bachelor_passing_year is not None:
            return 'masters'
        return 'bachelors'

    def clean(self):
        super().clean()
        errors = {}

        if self.mobile and sum(ch.isdigit() for ch in self.mobile) < 8:
            errors['mobile'] = 'Mobile number must contain at least 8 digits.'

        if (
            self.ssc_passing_year is not None
            and self.hsc_passing_year is not None
            and self.hsc_passing_year < self.ssc_passing_year
        ):
            errors['hsc_passing_year'] = 'HSC passing year cannot be earlier than SSC passing year.'

        has_cgpa = self.bachelor_cgpa is not None
        has_year = self.bachelor_passing_year is not None
        if has_cgpa != has_year:
            missing_field = 'bachelor_passing_year' if has_cgpa else 'bachelor_cgpa'
            errors[missing_field] = (
                "Please enter both Bachelor's CGPA and passing year, or leave both blank."
            )

        if (
            has_year
            and self.hsc_passing_year is not None
            and self.bachelor_passing_year < self.hsc_passing_year
        ):
            errors['bachelor_passing_year'] = (
                "Bachelor's passing year cannot be earlier than HSC passing year."
            )

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f'{self.full_name} ({self.study_level})'
