import re
from decimal import Decimal
from urllib.parse import urlparse

from .course_title_rules import non_program_reason, without_icons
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
    ('faculty_department', 'Faculty / Department'),
    ('study_mode', 'Study Mode'),
    ('duration', 'Duration'),
    ('campus', 'Campus'),
    ('intake', 'Intakes'),
    ('application_opening_date', 'Application Opening Date'),
    ('application_deadline', 'Application Deadline'),
    ('tuition_fee', 'International Tuition Fee'),
    ('semester_tuition_fee', 'Semester Tuition Fee'),
    ('currency', 'Currency'),
    ('tuition_academic_year', 'Tuition Academic Year'),
    ('tuition_fee_period', 'Fee Period'),
    ('total_program_fee', 'Total Program Fee'),
    ('additional_mandatory_fees', 'Additional Mandatory Fees'),
    ('application_fee', 'Application Fee'),
    ('initial_deposit', 'Initial Deposit'),
    ('teaching_language', 'Teaching Language'),
    ('min_ielts_overall', 'IELTS Overall'),
    ('min_ielts_listening', 'IELTS Listening'),
    ('min_ielts_reading', 'IELTS Reading'),
    ('min_ielts_writing', 'IELTS Writing'),
    ('min_ielts_speaking', 'IELTS Speaking'),
    ('min_pte_overall', 'PTE Overall'),
    ('min_pte_band_notes', 'PTE Band Requirements'),
    ('moi_policy', 'MOI Policy'),
    ('moi_notes', 'MOI Policy Notes'),
    ('min_ssc_gpa', 'Minimum SSC GPA'),
    ('min_hsc_gpa', 'Minimum HSC GPA'),
    ('min_bachelor_cgpa', 'Minimum Bachelor CGPA'),
    ('min_gpa_cgpa', 'Minimum GPA / CGPA'),
    ('grading_scale', 'Grading Scale'),
    ('academic_background_requirements', 'Academic Background Requirements'),
    ('subject_prerequisites', 'Subject Prerequisites'),
    ('additional_requirements', 'Additional Admission Requirements'),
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
    sync_update_policy = models.CharField(
        max_length=20,
        choices=UPDATE_POLICY_OVERRIDE_CHOICES,
        blank=True,
        default='',
        help_text='Country-level update policy (overrides global default unless overridden by university/course/field).',
    )
    auto_sync_enabled = models.BooleanField(
        default=True,
        help_text='Include this country in scheduled global discovery and synchronization runs.',
    )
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
    CONTROL_IDLE = 'idle'
    CONTROL_RUNNING = 'running'
    CONTROL_PAUSED = 'paused'
    CONTROL_STOPPED = 'stopped'
    SYNC_CONTROL_CHOICES = [
        (CONTROL_IDLE, 'Idle'),
        (CONTROL_RUNNING, 'Running'),
        (CONTROL_PAUSED, 'Paused'),
        (CONTROL_STOPPED, 'Stopped'),
    ]
    sync_control_state = models.CharField(
        max_length=20,
        choices=SYNC_CONTROL_CHOICES,
        default=CONTROL_IDLE,
        help_text='Optional administrator control state for background/batch synchronization.',
    )
    next_scheduled_sync_at = models.DateTimeField(null=True, blank=True)
    current_checkpoint_notes = models.CharField(max_length=255, blank=True, default='')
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

    RECOGNITION_RECOGNIZED = 'recognized'
    RECOGNITION_PENDING = 'pending_verification'
    RECOGNITION_INCOMPLETE = 'incomplete'
    RECOGNITION_STATUS_CHOICES = [
        (RECOGNITION_RECOGNIZED, 'Officially Recognized'),
        (RECOGNITION_PENDING, 'Pending Domain / Source Verification'),
        (RECOGNITION_INCOMPLETE, 'Incomplete Record'),
    ]

    INSTITUTION_TYPE_PUBLIC = 'public'
    INSTITUTION_TYPE_PRIVATE = 'private'
    INSTITUTION_TYPE_NATIONAL = 'national'
    INSTITUTION_TYPE_RESEARCH = 'research'
    INSTITUTION_TYPE_SPECIALIST = 'specialist'
    INSTITUTION_TYPE_UNIVERSITY_COLLEGE = 'university_college'
    INSTITUTION_TYPE_INDEPENDENT_COLLEGE = 'independent_college'
    INSTITUTION_TYPE_VOCATIONAL = 'vocational'
    INSTITUTION_TYPE_NON_DEGREE = 'non_degree'
    INSTITUTION_TYPE_BRANCH = 'branch_campus'
    INSTITUTION_TYPE_RECOGNIZED_HEI = 'recognized_hei'
    INSTITUTION_TYPE_CHOICES = [
        (INSTITUTION_TYPE_PUBLIC, 'Public University'),
        (INSTITUTION_TYPE_PRIVATE, 'Private University'),
        (INSTITUTION_TYPE_NATIONAL, 'National University'),
        (INSTITUTION_TYPE_RESEARCH, 'Research University'),
        (INSTITUTION_TYPE_SPECIALIST, 'Specialist University'),
        (INSTITUTION_TYPE_UNIVERSITY_COLLEGE, 'University College'),
        (INSTITUTION_TYPE_INDEPENDENT_COLLEGE, 'Independent College'),
        (INSTITUTION_TYPE_VOCATIONAL, 'Vocational Institution'),
        (INSTITUTION_TYPE_NON_DEGREE, 'Non-Degree Provider'),
        (INSTITUTION_TYPE_BRANCH, 'International Branch Campus'),
        (INSTITUTION_TYPE_RECOGNIZED_HEI, 'Recognised Degree-Awarding HEI'),
    ]

    INSTITUTION_STATUS_ACTIVE = 'active'
    INSTITUTION_STATUS_SUSPENDED = 'suspended'
    INSTITUTION_STATUS_MERGED = 'merged'
    INSTITUTION_STATUS_CLOSED = 'closed'
    INSTITUTION_STATUS_UNVERIFIED = 'unverified'
    INSTITUTION_STATUS_CHOICES = [
        (INSTITUTION_STATUS_ACTIVE, 'Active'),
        (INSTITUTION_STATUS_SUSPENDED, 'Suspended'),
        (INSTITUTION_STATUS_MERGED, 'Merged'),
        (INSTITUTION_STATUS_CLOSED, 'Closed'),
        (INSTITUTION_STATUS_UNVERIFIED, 'Unverified'),
    ]

    VERIF_DISCOVERED = 'DISCOVERED'
    VERIF_DOMAIN_VERIFIED = 'OFFICIAL_DOMAIN_VERIFIED'
    VERIF_SOURCE_IN_PROGRESS = 'SOURCE_COLLECTION_IN_PROGRESS'
    VERIF_COURSE_IN_PROGRESS = 'COURSE_COLLECTION_IN_PROGRESS'
    VERIF_PARTIAL = 'PARTIALLY_VERIFIED'
    VERIF_VERIFIED = 'VERIFIED'
    VERIF_RETRY_PENDING = 'RETRY_PENDING'
    VERIF_RESTRICTED = 'SOURCE_ACCESS_RESTRICTED'
    VERIF_MANUAL_REVIEW = 'MANUAL_REVIEW_REQUIRED'
    VERIF_INACTIVE = 'INACTIVE'
    COLLECTION_STATUS_CHOICES = [
        (VERIF_DISCOVERED, 'Discovered'),
        (VERIF_DOMAIN_VERIFIED, 'Official Domain Verified'),
        (VERIF_SOURCE_IN_PROGRESS, 'Source Collection In Progress'),
        (VERIF_COURSE_IN_PROGRESS, 'Course Collection In Progress'),
        (VERIF_PARTIAL, 'Partially Verified'),
        (VERIF_VERIFIED, 'Verified'),
        (VERIF_RETRY_PENDING, 'Retry Pending'),
        (VERIF_RESTRICTED, 'Source Access Restricted'),
        (VERIF_MANUAL_REVIEW, 'Manual Review Required'),
        (VERIF_INACTIVE, 'Inactive'),
    ]

    RANKING_RANKED = 'RANKED'
    RANKING_NOT_RANKED = 'NOT_RANKED_IN_VERIFIED_EDITION'
    RANKING_UNVERIFIED = 'RANKING_NOT_YET_VERIFIED'
    RANKING_UNAVAILABLE = 'SOURCE_ACCESS_UNAVAILABLE'
    RANKING_STATUS_CHOICES = [
        (RANKING_RANKED, 'Ranked'),
        (RANKING_NOT_RANKED, 'Not Ranked in Verified Edition'),
        (RANKING_UNVERIFIED, 'Ranking Not Yet Verified'),
        (RANKING_UNAVAILABLE, 'Source Access Unavailable'),
    ]

    country = models.ForeignKey(
        Country,
        on_delete=models.CASCADE,
        related_name='universities',
    )
    name = models.CharField(max_length=255, db_index=True)
    local_name = models.CharField(max_length=255, blank=True, default='')
    canonical_name = models.CharField(max_length=255, blank=True, default='')
    canonical_key = models.CharField(max_length=255, blank=True, default='', db_index=True)
    slug = models.SlugField(max_length=255, unique=True, blank=True)
    institution_type = models.CharField(
        max_length=32,
        choices=INSTITUTION_TYPE_CHOICES,
        blank=True,
        default=INSTITUTION_TYPE_RECOGNIZED_HEI,
    )
    institution_status = models.CharField(
        max_length=24,
        choices=INSTITUTION_STATUS_CHOICES,
        blank=True,
        default=INSTITUTION_STATUS_ACTIVE,
    )
    verification_status = models.CharField(
        max_length=40,
        choices=COLLECTION_STATUS_CHOICES,
        blank=True,
        default=VERIF_DISCOVERED,
        db_index=True,
    )
    campus_location = models.CharField(
        max_length=255,
        blank=True,
        default='',
        help_text='Main campus city/location (optional when first adding a university).',
    )
    main_campus = models.CharField(max_length=255, blank=True, default='')
    city = models.CharField(max_length=120, blank=True, default='')
    state_province = models.CharField(max_length=120, blank=True, default='', verbose_name='State / Province')
    established_year = models.PositiveSmallIntegerField(null=True, blank=True)
    admission_contact_email = models.CharField(max_length=254, blank=True, default='')
    description = models.TextField(blank=True, default='')
    accreditation_information = models.TextField(blank=True, default='')
    LOGO_VERIFIED_LOCAL = 'verified_local'
    LOGO_REMOTE_ONLY = 'remote_only'
    LOGO_MISSING = 'missing'
    LOGO_FAILED = 'failed'
    LOGO_STATUS_CHOICES = [
        (LOGO_VERIFIED_LOCAL, 'Verified Local Asset'),
        (LOGO_REMOTE_ONLY, 'Remote URL Only'),
        (LOGO_MISSING, 'Missing Logo'),
        (LOGO_FAILED, 'Failed Verification'),
    ]

    logo_url = models.URLField(max_length=500, blank=True, default='', verbose_name='University logo URL')
    logo_source_url = models.URLField(max_length=500, blank=True, default='')
    logo_storage_path = models.CharField(max_length=300, blank=True, default='')
    logo_attribution = models.CharField(max_length=255, blank=True, default='')
    logo_verified_at = models.DateTimeField(null=True, blank=True)
    logo_status = models.CharField(
        max_length=24,
        choices=LOGO_STATUS_CHOICES,
        blank=True,
        default='',
        db_index=True,
    )
    logo_error = models.CharField(max_length=255, blank=True, default='')
    official_legal_name = models.CharField(max_length=255, blank=True, default='')
    official_identifier = models.CharField(
        max_length=120,
        blank=True,
        default='',
        db_index=True,
        help_text='Official institutional ID (e.g. TEQSA/CRICOS/UKPRN/ROR/MQA code).',
    )
    official_website = models.URLField(blank=True, default='')
    official_domain = models.CharField(max_length=255, blank=True, default='', db_index=True)
    admission_website = models.URLField(max_length=500, blank=True, default='', verbose_name='Official admission website')
    international_page_url = models.URLField(max_length=500, blank=True, default='')
    undergrad_catalogue_url = models.URLField(max_length=500, blank=True, default='')
    postgrad_catalogue_url = models.URLField(max_length=500, blank=True, default='')
    tuition_page_url = models.URLField(max_length=500, blank=True, default='')
    scholarship_page_url = models.URLField(max_length=500, blank=True, default='')
    english_page_url = models.URLField(max_length=500, blank=True, default='')
    bangladesh_requirements_url = models.URLField(max_length=500, blank=True, default='')
    academic_calendar_url = models.URLField(max_length=500, blank=True, default='')
    application_portal_url = models.URLField(max_length=500, blank=True, default='')
    course_catalogue_url = models.URLField(
        blank=True,
        default='',
        help_text='Optional Course Catalogue URL. Leave blank to auto-discover from official website navigation.',
    )
    recognition_source_name = models.CharField(max_length=255, blank=True, default='')
    recognition_source_url = models.URLField(max_length=500, blank=True, default='')
    qs_source_url = models.URLField(max_length=500, blank=True, default='', verbose_name='Official QS ranking source URL')
    qs_last_checked_at = models.DateTimeField(null=True, blank=True)
    ranking_status = models.CharField(
        max_length=40,
        choices=RANKING_STATUS_CHOICES,
        blank=True,
        default=RANKING_UNVERIFIED,
    )
    qs_rank_display = models.CharField(max_length=40, blank=True, default='')
    recognition_status = models.CharField(
        max_length=24,
        choices=RECOGNITION_STATUS_CHOICES,
        blank=True,
        default=RECOGNITION_RECOGNIZED,
        db_index=True,
    )
    source_status = models.CharField(max_length=40, blank=True, default='')
    last_successful_sync_at = models.DateTimeField(null=True, blank=True)
    adapter_key = models.CharField(
        max_length=64,
        blank=True,
        default='generic_official',
        help_text='Source adapter used to synchronize official university data.',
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
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name_plural = 'Universities'
        indexes = [
            models.Index(fields=['country', 'is_active'], name='uni_country_active_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['country', 'name'],
                name='unique_university_per_country',
            ),
        ]

    @staticmethod
    def build_canonical_key(raw_name):
        cleaned = (raw_name or '').strip().lower()
        cleaned = re.sub(r'^the\s+', '', cleaned)
        cleaned = re.sub(r'\s*\([^)]*\)\s*', ' ', cleaned)
        cleaned = re.sub(r'\s*&\s*', ' and ', cleaned)
        cleaned = re.sub(r'\buniversiti\b', 'university', cleaned)
        cleaned = re.sub(r'[^a-z0-9]+', '', cleaned)
        return cleaned[:255]

    def save(self, *args, **kwargs):
        if self.name:
            self.canonical_key = self.build_canonical_key(self.name)
        if self.official_website:
            host = (urlparse(self.official_website).hostname or '').lower().removeprefix('www.')
            if host:
                self.official_domain = host[:255]
        if not self.recognition_status:
            self.recognition_status = self.RECOGNITION_RECOGNIZED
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
    degree_level = models.CharField(max_length=20, choices=DEGREE_LEVEL_CHOICES, db_index=True)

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
    DEGREE_GRAD_CERT = 'graduate_certificate'
    DEGREE_GRAD_DIPLOMA = 'graduate_diploma'
    DEGREE_ASSOCIATE = 'associate'
    DEGREE_FOUNDATION = 'foundation'
    DEGREE_SHORT = 'short_course'
    DEGREE_DOCTORAL = 'doctoral'
    DEGREE_OTHER = 'other'
    DEGREE_LEVEL_CHOICES = [
        (DEGREE_BACHELORS, "Bachelor's"),
        (DEGREE_MASTERS, "Master's"),
        (DEGREE_GRAD_CERT, 'Graduate Certificate'),
        (DEGREE_GRAD_DIPLOMA, 'Graduate Diploma'),
        (DEGREE_ASSOCIATE, 'Associate Degree'),
        (DEGREE_FOUNDATION, 'Foundation Program'),
        (DEGREE_SHORT, 'Short Course'),
        (DEGREE_DOCTORAL, 'Doctoral'),
        (DEGREE_OTHER, 'Other'),
    ]

    COURSE_STATUS_ACTIVE = 'active'
    COURSE_STATUS_DISCONTINUED = 'discontinued'
    COURSE_STATUS_SUSPENDED = 'suspended'
    COURSE_STATUS_CHOICES = [
        (COURSE_STATUS_ACTIVE, 'Active'),
        (COURSE_STATUS_DISCONTINUED, 'Discontinued'),
        (COURSE_STATUS_SUSPENDED, 'Suspended'),
    ]

    MOI_ACCEPTED = 'accepted'
    MOI_NOT_ACCEPTED = 'not_accepted'
    MOI_CONDITIONAL = 'conditional'
    MOI_UNAVAILABLE = 'unavailable'
    MOI_POLICY_CHOICES = [
        (MOI_ACCEPTED, 'MOI Accepted'),
        (MOI_NOT_ACCEPTED, 'MOI Not Accepted'),
        (MOI_CONDITIONAL, 'MOI Conditionally Accepted'),
        (MOI_UNAVAILABLE, 'Information Not Available'),
    ]

    TEACHING_LANG_ENGLISH = 'English'
    TEACHING_LANG_KOREAN = 'Korean'
    TEACHING_LANG_ENGLISH_AND_KOREAN = 'English and Korean'
    TEACHING_LANG_OTHER = 'Other'
    TEACHING_LANG_UNKNOWN = 'Unknown'
    TEACHING_LANGUAGE_CHOICES = [
        (TEACHING_LANG_ENGLISH, 'English'),
        (TEACHING_LANG_KOREAN, 'Korean'),
        (TEACHING_LANG_ENGLISH_AND_KOREAN, 'English and Korean'),
        (TEACHING_LANG_OTHER, 'Other'),
        (TEACHING_LANG_UNKNOWN, 'Unknown'),
    ]

    university = models.ForeignKey(
        University,
        on_delete=models.CASCADE,
        related_name='courses',
    )
    faculty = models.ForeignKey(
        'Faculty',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='courses',
    )
    name = models.CharField(max_length=255, verbose_name='Course name')
    official_course_name = models.CharField(max_length=255, blank=True, default='')
    program_code = models.CharField(
        max_length=64,
        blank=True,
        default='',
        help_text='Optional official program/CRICOS/UCAS code to distinguish similar course names.',
    )
    degree_level = models.CharField(max_length=20, choices=DEGREE_LEVEL_CHOICES, db_index=True)
    degree_type = models.CharField(max_length=64, blank=True, default='')
    subject_area = models.CharField(max_length=160, blank=True, default='')
    specialization = models.CharField(max_length=160, blank=True, default='')
    course_status = models.CharField(
        max_length=24,
        choices=COURSE_STATUS_CHOICES,
        blank=True,
        default=COURSE_STATUS_ACTIVE,
    )
    international_student_availability = models.BooleanField(null=True, blank=True, default=True)
    teaching_language = models.CharField(
        max_length=60,
        choices=TEACHING_LANGUAGE_CHOICES,
        blank=True,
        default=TEACHING_LANG_UNKNOWN,
    )
    academic_year = models.CharField(max_length=32, blank=True, default='')
    faculty_department = models.CharField(max_length=255, blank=True, default='', verbose_name='Faculty / Department')
    course_overview = models.TextField(blank=True, default='')
    study_mode = models.CharField(max_length=100, blank=True, default='', help_text='e.g. Full-time, On-campus, Hybrid.')

    tuition_fee = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
    )
    semester_tuition_fee = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
        help_text='International semester tuition fee if published separately from annual tuition.',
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
    total_program_fee = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
        help_text='Total full-program fee if explicitly published separately from annual tuition.',
    )
    additional_mandatory_fees = models.TextField(blank=True, default='')
    per_credit_fee = models.CharField(max_length=120, blank=True, default='')
    application_fee = models.CharField(max_length=120, blank=True, default='')
    initial_deposit = models.CharField(max_length=120, blank=True, default='')
    credit_requirements = models.CharField(max_length=120, blank=True, default='')
    tuition_source_url = models.URLField(max_length=500, blank=True, default='')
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
    application_opening_date = models.CharField(max_length=120, blank=True, default='')
    application_deadline = models.CharField(max_length=120, blank=True, default='')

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
    ielts_test_type = models.CharField(
        max_length=80,
        blank=True,
        default='',
        help_text='Accepted IELTS test type, e.g. IELTS Academic (leave blank if unverified).',
    )
    min_pte_overall = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(10), MaxValueValidator(90)],
        verbose_name='Minimum PTE Academic overall',
    )
    min_pte_band_notes = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name='PTE band / skill requirements',
    )
    toefl_requirement = models.CharField(max_length=80, blank=True, default='')
    duolingo_requirement = models.CharField(max_length=80, blank=True, default='')
    topik_requirement = models.CharField(max_length=80, blank=True, default='')
    moi_policy = models.CharField(
        max_length=24,
        choices=MOI_POLICY_CHOICES,
        blank=True,
        default=MOI_UNAVAILABLE,
        verbose_name='MOI acceptance policy',
    )
    moi_notes = models.TextField(blank=True, default='', verbose_name='MOI conditions / notes')
    moi_source_url = models.URLField(max_length=500, blank=True, default='', verbose_name='Official MOI policy source URL')

    min_ssc_gpa = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00')), MaxValueValidator(Decimal('5.00'))],
        verbose_name='Minimum SSC GPA (out of 5.00)',
    )
    min_hsc_gpa = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00')), MaxValueValidator(Decimal('5.00'))],
        verbose_name='Minimum HSC GPA (out of 5.00)',
    )
    min_bachelor_cgpa = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00')), MaxValueValidator(Decimal('4.00'))],
        verbose_name="Minimum Bachelor's CGPA (out of 4.00)",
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
    subject_prerequisites = models.TextField(blank=True, default='')
    additional_requirements = models.TextField(blank=True, default='')
    work_experience_requirement = models.CharField(max_length=255, blank=True, default='')
    portfolio_interview_requirement = models.CharField(max_length=255, blank=True, default='')
    required_documents = models.TextField(blank=True, default='')
    scholarship_details = models.TextField(
        blank=True,
        default='',
        help_text='Scholarship opportunities and conditions (leave blank if not verified).',
    )
    official_source_url = models.URLField(blank=True, default='')
    entry_requirements_source_url = models.URLField(max_length=500, blank=True, default='')
    english_requirements_source_url = models.URLField(max_length=500, blank=True, default='')
    scholarship_source_url = models.URLField(max_length=500, blank=True, default='')
    application_portal_url = models.URLField(max_length=500, blank=True, default='')
    verification_date = models.DateField(null=True, blank=True)
    is_verified = models.BooleanField(
        default=False,
        help_text='Marked True when verified against official course sources.',
    )
    VERIF_VERIFIED = 'VERIFIED'
    VERIF_PARTIAL = 'PARTIALLY_VERIFIED'
    VERIF_MISSING = 'MISSING_INFORMATION'
    VERIF_CONFLICTING = 'CONFLICTING_INFORMATION'
    VERIF_OUTDATED = 'OUTDATED_INFORMATION'
    VERIF_PENDING = 'PENDING_REVIEW'
    COURSE_VERIFICATION_CHOICES = [
        (VERIF_VERIFIED, 'Verified'),
        (VERIF_PARTIAL, 'Partially Verified'),
        (VERIF_MISSING, 'Missing Information'),
        (VERIF_CONFLICTING, 'Conflicting Information'),
        (VERIF_OUTDATED, 'Outdated Information'),
        (VERIF_PENDING, 'Pending Review'),
    ]
    verification_status = models.CharField(
        max_length=32,
        choices=COURSE_VERIFICATION_CHOICES,
        default=VERIF_MISSING,
        db_index=True,
    )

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
        db_index=True,
        help_text='Only approved courses are shown to students on the website.',
    )
    normalized_course_title = models.CharField(max_length=255, blank=True, default='', db_index=True)
    canonical_course_url = models.URLField(max_length=500, blank=True, default='', db_index=True)
    deduplication_group_id = models.CharField(max_length=64, blank=True, default='', db_index=True)
    canonical_course = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='merged_duplicates',
    )
    is_duplicate_merged = models.BooleanField(default=False, db_index=True)
    source_check_missing = models.BooleanField(
        default=False,
        help_text='Marked True if daily sync could not find the source page; record is preserved.',
    )
    last_checked_at = models.DateTimeField(null=True, blank=True)

    is_demo = models.BooleanField(
        default=True,
        help_text='Indicates a clearly labeled demonstration record for testing.',
    )
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['degree_level', 'name']
        verbose_name = 'Course / Program'
        verbose_name_plural = 'Courses / Programs'
        indexes = [
            models.Index(
                fields=['university', 'is_active', 'is_approved', 'is_duplicate_merged', 'degree_level'],
                name='course_uni_active_lvl_idx',
            ),
        ]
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
        if not self.moi_policy:
            self.moi_policy = self.MOI_UNAVAILABLE
        errors = {}

        if self.is_active and self.is_approved:
            self.name = without_icons(self.name)
            reason = non_program_reason(self.name, self.official_source_url)
            if reason:
                errors['name'] = reason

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
    faculty_department = models.CharField(max_length=255, blank=True, default='')
    study_mode = models.CharField(max_length=100, blank=True, default='')
    tuition_fee = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=10, blank=True, default='')
    tuition_academic_year = models.CharField(max_length=32, blank=True, default='')
    tuition_fee_period = models.CharField(max_length=40, blank=True, default='')
    total_program_fee = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    additional_mandatory_fees = models.TextField(blank=True, default='')
    duration = models.CharField(max_length=100, blank=True, default='')
    campus = models.CharField(max_length=255, blank=True, default='')
    intake = models.CharField(max_length=120, blank=True, default='')
    application_opening_date = models.CharField(max_length=120, blank=True, default='')
    application_deadline = models.CharField(max_length=120, blank=True, default='')
    min_ielts_overall = models.DecimalField(max_digits=2, decimal_places=1, null=True, blank=True)
    min_ielts_listening = models.DecimalField(max_digits=2, decimal_places=1, null=True, blank=True)
    min_ielts_reading = models.DecimalField(max_digits=2, decimal_places=1, null=True, blank=True)
    min_ielts_writing = models.DecimalField(max_digits=2, decimal_places=1, null=True, blank=True)
    min_ielts_speaking = models.DecimalField(max_digits=2, decimal_places=1, null=True, blank=True)
    min_pte_overall = models.PositiveSmallIntegerField(null=True, blank=True)
    min_pte_band_notes = models.CharField(max_length=255, blank=True, default='')
    moi_policy = models.CharField(
        max_length=24,
        choices=Course.MOI_POLICY_CHOICES,
        blank=True,
        default=Course.MOI_UNAVAILABLE,
    )
    moi_notes = models.TextField(blank=True, default='')
    min_ssc_gpa = models.DecimalField(max_digits=3, decimal_places=2, null=True, blank=True)
    min_hsc_gpa = models.DecimalField(max_digits=3, decimal_places=2, null=True, blank=True)
    min_bachelor_cgpa = models.DecimalField(max_digits=3, decimal_places=2, null=True, blank=True)
    min_gpa_cgpa = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    grading_scale = models.CharField(max_length=60, blank=True, default='')
    academic_background_requirements = models.TextField(blank=True, default='')
    subject_prerequisites = models.TextField(blank=True, default='')
    additional_requirements = models.TextField(blank=True, default='')
    work_experience_requirement = models.CharField(max_length=255, blank=True, default='')
    portfolio_interview_requirement = models.CharField(max_length=255, blank=True, default='')
    required_documents = models.TextField(blank=True, default='')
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


class SubjectTaxonomy(models.Model):
    """Normalized academic subject / major taxonomy with abbreviations, synonyms, and related fields."""

    canonical_name = models.CharField(max_length=160, unique=True)
    slug = models.SlugField(max_length=180, unique=True)
    discipline = models.CharField(max_length=100, db_index=True)
    parent_discipline = models.CharField(max_length=100, blank=True, default='')
    abbreviations = models.JSONField(default=list, blank=True)
    synonyms = models.JSONField(default=list, blank=True)
    related_disciplines = models.JSONField(default=list, blank=True)
    evidence_source = models.CharField(max_length=255, blank=True, default='')
    is_active = models.BooleanField(default=True, db_index=True)
    display_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_order', 'discipline', 'canonical_name']
        verbose_name = 'Subject Taxonomy'
        verbose_name_plural = 'Subject Taxonomies'

    def __str__(self):
        return f'{self.canonical_name} ({self.discipline})'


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
    bachelor_subject_raw = models.CharField(
        max_length=160,
        blank=True,
        default='',
        verbose_name="Bachelor's Subject / Major",
    )
    bachelor_subject_normalized = models.CharField(
        max_length=160,
        blank=True,
        default='',
        verbose_name='Normalized Subject / Major',
    )
    bachelor_subject_taxonomy = models.ForeignKey(
        SubjectTaxonomy,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='student_profiles',
    )
    bachelor_subject_match_confidence = models.CharField(
        max_length=32,
        blank=True,
        default='',
    )
    bachelor_subject_updated_at = models.DateTimeField(null=True, blank=True)

    ielts_overall = models.DecimalField(
        max_digits=2,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal('0.0')),
            MaxValueValidator(Decimal('9.0')),
            validate_ielts_half_step,
        ],
    )
    pte_overall = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(10), MaxValueValidator(90)],
        verbose_name='PTE Academic overall score',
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

    @property
    def has_english_test(self):
        return self.ielts_overall is not None or self.pte_overall is not None

    @property
    def bachelor_subject_display(self):
        return self.bachelor_subject_normalized or self.bachelor_subject_raw

    def clean(self):
        super().clean()
        errors = {}

        if self.mobile:
            digits = [ch for ch in self.mobile if ch.isdigit()]
            if len(digits) < 8:
                errors['mobile'] = 'Mobile number must contain at least 8 digits.'
            elif set(digits) == {'0'}:
                errors['mobile'] = 'Enter a valid mobile number (zero-only numbers are not allowed).'

        if (
            self.ssc_passing_year is not None
            and self.hsc_passing_year is not None
            and self.hsc_passing_year < self.ssc_passing_year
        ):
            errors['hsc_passing_year'] = 'HSC passing year cannot be earlier than SSC passing year.'

        has_cgpa = self.bachelor_cgpa is not None
        has_year = self.bachelor_passing_year is not None
        has_subject = bool((self.bachelor_subject_raw or '').strip())
        if has_cgpa != has_year:
            missing_field = 'bachelor_passing_year' if has_cgpa else 'bachelor_cgpa'
            errors[missing_field] = (
                "Please enter both Bachelor's CGPA and passing year, or leave both blank."
            )
        elif has_subject and not has_cgpa and not has_year:
            errors['bachelor_cgpa'] = (
                "Please enter your Bachelor's CGPA and passing year to apply Master's subject matching, "
                "or leave Subject / Major blank to explore Bachelor's programs."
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


class Campus(models.Model):
    """Campus location belonging to a University."""

    university = models.ForeignKey(
        University,
        on_delete=models.CASCADE,
        related_name='campuses',
    )
    name = models.CharField(max_length=255)
    city = models.CharField(max_length=120, blank=True, default='')
    state_province = models.CharField(max_length=120, blank=True, default='')
    country_name = models.CharField(max_length=100, blank=True, default='')
    address = models.CharField(max_length=255, blank=True, default='')
    official_source_url = models.URLField(max_length=500, blank=True, default='')
    verification_status = models.CharField(max_length=32, blank=True, default='VERIFIED')
    is_main = models.BooleanField(default=False)

    class Meta:
        ordering = ['-is_main', 'name']
        verbose_name_plural = 'Campuses'
        constraints = [
            models.UniqueConstraint(fields=['university', 'name'], name='unique_campus_per_university'),
        ]

    def __str__(self):
        return f'{self.name} — {self.university.name}'


class Faculty(models.Model):
    """Academic faculty / department linked to a University."""

    university = models.ForeignKey(University, on_delete=models.CASCADE, related_name='faculties')
    faculty_name = models.CharField(max_length=255)
    department_name = models.CharField(max_length=255, blank=True, default='')
    official_source_url = models.URLField(max_length=500, blank=True, default='')

    class Meta:
        verbose_name_plural = 'Faculties'
        constraints = [
            models.UniqueConstraint(
                fields=['university', 'faculty_name', 'department_name'],
                name='unique_faculty_dept_per_uni',
            ),
        ]

    def __str__(self):
        return f'{self.faculty_name} — {self.university.name}'


class CourseCampus(models.Model):
    """Many-to-many link with delivery mode between Course and Campus."""

    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='course_campuses')
    campus = models.ForeignKey(Campus, on_delete=models.CASCADE, related_name='course_links')
    delivery_mode = models.CharField(max_length=100, blank=True, default='')
    official_source_url = models.URLField(max_length=500, blank=True, default='')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['course', 'campus'], name='unique_course_campus_link'),
        ]


class AcademicRequirement(models.Model):
    """Normalized course/university academic admission criteria with official source support."""

    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='academic_requirements')
    applicant_country = models.CharField(max_length=80, blank=True, default='International', db_index=True)
    qualification_level = models.CharField(max_length=80, blank=True, default='')
    required_qualification = models.CharField(max_length=255, blank=True, default='')
    required_degree_subject = models.CharField(max_length=255, blank=True, default='')
    accepted_subjects = models.TextField(blank=True, default='')
    accepted_disciplines = models.JSONField(default=list, blank=True)
    related_disciplines = models.JSONField(default=list, blank=True)
    required_modules = models.TextField(blank=True, default='')
    minimum_gpa = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    maximum_gpa_scale = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    minimum_percentage = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    equivalent_grade = models.CharField(max_length=120, blank=True, default='')
    min_bachelor_duration = models.CharField(max_length=80, blank=True, default='')
    required_subjects = models.TextField(blank=True, default='')
    prerequisite_requirements = models.TextField(blank=True, default='')
    work_experience_requirement = models.CharField(max_length=255, blank=True, default='')
    portfolio_requirement = models.CharField(max_length=255, blank=True, default='')
    any_discipline = models.BooleanField(default=False, db_index=True)
    conversion_course = models.BooleanField(default=False, db_index=True)
    case_by_case = models.BooleanField(default=False, db_index=True)
    additional_requirements = models.TextField(blank=True, default='')
    requirement_scope = models.CharField(max_length=40, blank=True, default='course')
    academic_year = models.CharField(max_length=32, blank=True, default='')
    official_source_url = models.URLField(max_length=500, blank=True, default='')
    supporting_text = models.TextField(blank=True, default='')
    rule_confidence = models.CharField(max_length=32, blank=True, default='verified')
    verification_status = models.CharField(max_length=32, blank=True, default='VERIFIED')
    last_verified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['applicant_country', '-last_verified_at']


class FieldProvenance(models.Model):
    """Per-field official extraction provenance for courses and universities."""

    course = models.ForeignKey(
        Course,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='field_provenance',
    )
    university = models.ForeignKey(
        University,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='field_provenance',
    )
    field_name = models.CharField(max_length=80, db_index=True)
    source_url = models.URLField(max_length=500, blank=True, default='')
    source_institution = models.CharField(max_length=255, blank=True, default='')
    source_document = models.CharField(max_length=255, blank=True, default='')
    pdf_page_number = models.PositiveIntegerField(null=True, blank=True)
    applicable_year = models.CharField(max_length=32, blank=True, default='')
    applicable_intake = models.CharField(max_length=80, blank=True, default='')
    source_section = models.CharField(max_length=120, blank=True, default='')
    extraction_method = models.CharField(max_length=60, blank=True, default='structured_parser')
    confidence_score = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        default=Decimal('0.80'),
        validators=[MinValueValidator(Decimal('0.00')), MaxValueValidator(Decimal('1.00'))],
    )
    previous_value = models.TextField(blank=True, default='')
    evidence_excerpt = models.TextField(blank=True, default='')
    verification_status = models.CharField(max_length=32, blank=True, default='VERIFIED')
    last_verified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-last_verified_at', 'field_name']
        indexes = [
            models.Index(fields=['course', 'field_name']),
            models.Index(fields=['university', 'field_name']),
        ]

    def __str__(self):
        target = self.course.name if self.course_id else (self.university.name if self.university_id else 'General')
        return f'{target} :: {self.field_name} ({self.confidence_score})'


class EnglishRequirement(models.Model):
    """Normalized IELTS/PTE/English proficiency criterion grounded in official source text."""

    course = models.ForeignKey(
        Course,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='english_requirements',
    )
    university = models.ForeignKey(
        University,
        on_delete=models.CASCADE,
        related_name='english_requirements',
    )
    applicant_country = models.CharField(max_length=80, blank=True, default='International')
    test_type = models.CharField(max_length=32, db_index=True)
    test_variant = models.CharField(max_length=80, blank=True, default='')
    minimum_overall_score = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    listening_requirement = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    reading_requirement = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    writing_requirement = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    speaking_requirement = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    other_requirements = models.CharField(max_length=255, blank=True, default='')
    alternative_english_evidence = models.TextField(blank=True, default='')
    requirement_scope = models.CharField(max_length=40, blank=True, default='course')
    academic_year = models.CharField(max_length=32, blank=True, default='')
    official_source_url = models.URLField(max_length=500, blank=True, default='')
    supporting_text = models.TextField(blank=True, default='')
    verification_status = models.CharField(max_length=32, blank=True, default='VERIFIED')
    last_verified_at = models.DateTimeField(null=True, blank=True)


class MoiPolicy(models.Model):
    """Normalized Medium of Instruction policy record linked to a course or university."""

    STATE_EXPLICITLY_ACCEPTED = 'explicitly_accepted'
    STATE_ACCEPTED_CONDITIONAL = 'accepted_with_conditions'
    STATE_EXPLICITLY_NOT_ACCEPTED = 'explicitly_not_accepted'
    STATE_NOT_PUBLISHED = 'not_published'
    STATE_REQUIRES_CONFIRMATION = 'requires_confirmation'
    STATE_CHOICES = [
        (STATE_EXPLICITLY_ACCEPTED, 'Explicitly Accepted'),
        (STATE_ACCEPTED_CONDITIONAL, 'Accepted With Conditions'),
        (STATE_EXPLICITLY_NOT_ACCEPTED, 'Explicitly Not Accepted'),
        (STATE_NOT_PUBLISHED, 'Not Published'),
        (STATE_REQUIRES_CONFIRMATION, 'Requires Confirmation'),
    ]

    course = models.ForeignKey(
        Course,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='moi_policies',
    )
    university = models.ForeignKey(University, on_delete=models.CASCADE, related_name='moi_policies')
    accepted = models.BooleanField(null=True, blank=True)
    moi_status = models.CharField(max_length=32, choices=STATE_CHOICES, default=STATE_NOT_PUBLISHED)
    applicant_country = models.CharField(max_length=80, blank=True, default='Bangladesh')
    eligible_previous_institution = models.TextField(blank=True, default='')
    eligible_qualification = models.CharField(max_length=255, blank=True, default='')
    conditions = models.TextField(blank=True, default='')
    validity_period = models.CharField(max_length=120, blank=True, default='')
    required_documents = models.TextField(blank=True, default='')
    alternative_english_requirements = models.TextField(blank=True, default='')
    policy_scope = models.CharField(max_length=40, blank=True, default='course')
    academic_year = models.CharField(max_length=32, blank=True, default='')
    official_source_url = models.URLField(max_length=500, blank=True, default='')
    supporting_text = models.TextField(blank=True, default='')
    verification_status = models.CharField(max_length=32, blank=True, default='VERIFIED')
    last_verified_at = models.DateTimeField(null=True, blank=True)


class TuitionFee(models.Model):
    """Normalized international tuition fee record distinguishing annual vs total/unit fees."""

    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='tuition_fees')
    applicant_category = models.CharField(max_length=64, blank=True, default='International')
    currency = models.CharField(max_length=10, blank=True, default='')
    annual_fee = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    total_program_fee = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    fee_type = models.CharField(max_length=64, blank=True, default='annual')
    additional_fees = models.TextField(blank=True, default='')
    fee_unit = models.CharField(max_length=64, blank=True, default='per year')
    academic_year = models.CharField(max_length=32, blank=True, default='')
    effective_date = models.DateField(null=True, blank=True)
    official_source_url = models.URLField(max_length=500, blank=True, default='')
    supporting_text = models.TextField(blank=True, default='')
    verification_status = models.CharField(max_length=32, blank=True, default='VERIFIED')
    last_verified_at = models.DateTimeField(null=True, blank=True)


class CourseIntake(models.Model):
    """Normalized intake, opening date, deadline, and duration details for a Course."""

    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name='intakes')
    intake_name = models.CharField(max_length=120)
    intake_month = models.CharField(max_length=40, blank=True, default='')
    intake_year = models.PositiveSmallIntegerField(null=True, blank=True)
    application_open_date = models.CharField(max_length=120, blank=True, default='')
    application_deadline = models.CharField(max_length=120, blank=True, default='')
    international_deadline = models.CharField(max_length=120, blank=True, default='')
    duration_value = models.CharField(max_length=64, blank=True, default='')
    duration_unit = models.CharField(max_length=32, blank=True, default='')
    study_mode = models.CharField(max_length=100, blank=True, default='')
    is_expired = models.BooleanField(default=False)
    official_source_url = models.URLField(max_length=500, blank=True, default='')
    verification_status = models.CharField(max_length=32, blank=True, default='VERIFIED')
    last_verified_at = models.DateTimeField(null=True, blank=True)


class UniversityRanking(models.Model):
    """Historical and current verified QS World University Rankings per University."""

    university = models.ForeignKey(University, on_delete=models.CASCADE, related_name='rankings')
    ranking_provider = models.CharField(max_length=64, default='QS World University Rankings')
    ranking_type = models.CharField(max_length=64, default='World University Rankings')
    ranking_edition = models.CharField(max_length=32, blank=True, default='', db_index=True)
    world_rank = models.PositiveIntegerField(null=True, blank=True)
    rank_lower_bound = models.PositiveIntegerField(null=True, blank=True)
    rank_upper_bound = models.PositiveIntegerField(null=True, blank=True)
    rank_display_value = models.CharField(max_length=40, blank=True, default='')
    official_ranking_url = models.URLField(max_length=500, blank=True, default='')
    published_at = models.DateField(null=True, blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_verified_at = models.DateTimeField(null=True, blank=True)
    ranking_status = models.CharField(
        max_length=40,
        choices=University.RANKING_STATUS_CHOICES,
        default=University.RANKING_UNVERIFIED,
    )

    class Meta:
        ordering = ['-ranking_edition', '-last_verified_at']
        constraints = [
            models.UniqueConstraint(
                fields=['university', 'ranking_provider', 'ranking_edition'],
                name='unique_ranking_edition_per_uni',
            ),
        ]


class OfficialSource(models.Model):
    """Tracked official source URL, content hash, ETag, and HTTP health status."""

    university = models.ForeignKey(University, on_delete=models.CASCADE, related_name='official_sources')
    course = models.ForeignKey(
        Course,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='official_sources',
    )
    source_type = models.CharField(max_length=48, default='course_page')
    url_category = models.CharField(max_length=40, blank=True, default='general')
    source_url = models.URLField(max_length=500)
    canonical_url = models.URLField(max_length=500, blank=True, default='')
    page_title = models.CharField(max_length=255, blank=True, default='')
    extracted_text_reference = models.TextField(blank=True, default='')
    content_hash = models.CharField(max_length=64, blank=True, default='')
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    source_last_modified = models.CharField(max_length=120, blank=True, default='')
    etag = models.CharField(max_length=160, blank=True, default='')
    first_discovered_at = models.DateTimeField(auto_now_add=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_successful_fetch_at = models.DateTimeField(null=True, blank=True)
    consecutive_failures = models.PositiveSmallIntegerField(default=0)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    verification_status = models.CharField(max_length=32, blank=True, default='PENDING')
    error_message = models.TextField(blank=True, default='')

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['university', 'source_url'],
                name='unique_source_url_per_uni',
            ),
        ]


class SynchronizationJob(models.Model):
    """Granular source synchronization & hash-diff change log per university/source."""

    university = models.ForeignKey(University, on_delete=models.CASCADE, related_name='sync_jobs')
    source = models.ForeignKey(
        OfficialSource,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='sync_jobs',
    )
    synchronization_type = models.CharField(max_length=48, default='scheduled')
    previous_content_hash = models.CharField(max_length=64, blank=True, default='')
    current_content_hash = models.CharField(max_length=64, blank=True, default='')
    change_detected = models.BooleanField(default=False)
    changed_fields = models.TextField(blank=True, default='')
    processing_status = models.CharField(max_length=32, default='completed')
    started_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-started_at']


class Scholarship(models.Model):
    """Verified international scholarship record linked to a University and optionally a Course."""

    university = models.ForeignKey(
        University,
        on_delete=models.CASCADE,
        related_name='scholarships',
    )
    course = models.ForeignKey(
        Course,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='scholarships',
        help_text='Optional: leave blank if applicable across multiple university programs.',
    )
    name = models.CharField(max_length=255)
    provider = models.CharField(max_length=255, blank=True, default='')
    scholarship_type = models.CharField(max_length=80, blank=True, default='')
    amount_or_percentage = models.CharField(max_length=160, blank=True, default='')
    currency = models.CharField(max_length=12, blank=True, default='')
    tuition_discount_percentage = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    duration = models.CharField(max_length=100, blank=True, default='')
    eligibility_criteria = models.TextField(blank=True, default='')
    applicant_country = models.CharField(max_length=80, blank=True, default='International')
    degree_level_eligibility = models.CharField(max_length=80, blank=True, default='')
    min_gpa_cgpa = models.DecimalField(
        max_digits=4,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal('0.00'))],
        help_text='Optional minimum GPA/CGPA required for separate scholarship assessment.',
    )
    grading_scale = models.CharField(max_length=60, blank=True, default='')
    application_process = models.TextField(blank=True, default='')
    automatic_consideration = models.BooleanField(null=True, blank=True)
    deadline = models.CharField(max_length=120, blank=True, default='')
    applicable_intakes = models.CharField(max_length=120, blank=True, default='')
    benefits = models.TextField(blank=True, default='')
    official_website = models.URLField(max_length=500, blank=True, default='')
    supporting_text = models.TextField(blank=True, default='')
    scholarship_status = models.CharField(max_length=32, blank=True, default='active')
    verification_status = models.CharField(max_length=32, blank=True, default='VERIFIED')
    verification_date = models.DateField(null=True, blank=True)
    last_verified_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return f'{self.name} — {self.university.name}'


class EligibilityResult(models.Model):
    """Stored preliminary profile-based course eligibility assessment."""

    STATUS_ELIGIBLE = 'eligible'
    STATUS_POTENTIALLY_ELIGIBLE = 'potentially_eligible'
    STATUS_PROFILE_INCOMPLETE = 'profile_incomplete'
    STATUS_IMPROVEMENT_REQUIRED = 'improvement_required'
    STATUS_NOT_ELIGIBLE = 'not_eligible'
    STATUS_INSUFFICIENT_INFO = 'insufficient_information'
    STATUS_CHOICES = [
        (STATUS_ELIGIBLE, 'Meets Verified Criteria'),
        (STATUS_POTENTIALLY_ELIGIBLE, 'Potential Match'),
        (STATUS_PROFILE_INCOMPLETE, 'Profile Incomplete'),
        (STATUS_IMPROVEMENT_REQUIRED, 'Improvement Required'),
        (STATUS_NOT_ELIGIBLE, 'Requirements Not Met'),
        (STATUS_INSUFFICIENT_INFO, 'University Data Incomplete'),
    ]

    student_profile = models.ForeignKey(
        StudentProfile,
        on_delete=models.CASCADE,
        related_name='eligibility_results',
    )
    course = models.ForeignKey(
        Course,
        on_delete=models.CASCADE,
        related_name='eligibility_results',
    )
    overall_status = models.CharField(max_length=30, choices=STATUS_CHOICES, db_index=True)
    overall_match_status = models.CharField(max_length=48, blank=True, default='')
    academic_status = models.CharField(max_length=30, choices=STATUS_CHOICES)
    english_status = models.CharField(max_length=30, choices=STATUS_CHOICES)
    subject_status = models.CharField(max_length=32, blank=True, default='')
    subject_match_category = models.CharField(max_length=64, blank=True, default='')
    scholarship_status = models.CharField(max_length=64, blank=True, default='')
    matched_requirements = models.TextField(blank=True, default='')
    unmet_requirements = models.TextField(blank=True, default='')
    missing_requirements = models.TextField(blank=True, default='')
    evidence_summary = models.JSONField(default=list, blank=True)
    assessment_version = models.CharField(max_length=24, blank=True, default='2.1')
    explanation = models.TextField(blank=True, default='')
    evaluated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-evaluated_at']
        constraints = [
            models.UniqueConstraint(
                fields=['student_profile', 'course'],
                name='unique_eligibility_per_profile_course',
            ),
        ]

    def __str__(self):
        return f'{self.student_profile.full_name} -> {self.course.name}: {self.get_overall_status_display()}'


class CountryDiscoveryCoverage(models.Model):
    """Tracks authoritative institution discovery coverage and reconciliation per country."""

    country = models.OneToOneField(
        Country,
        on_delete=models.CASCADE,
        related_name='discovery_coverage',
    )
    authoritative_source_name = models.CharField(max_length=255, blank=True, default='')
    authoritative_source_url = models.URLField(max_length=500, blank=True, default='')
    authoritative_institution_count = models.PositiveIntegerField(null=True, blank=True)
    discovered_university_count = models.PositiveIntegerField(default=0)
    verified_universities_count = models.PositiveIntegerField(default=0)
    verified_domain_count = models.PositiveIntegerField(default=0)
    undergrad_catalogues_count = models.PositiveIntegerField(default=0)
    postgrad_catalogues_count = models.PositiveIntegerField(default=0)
    bachelors_universities_count = models.PositiveIntegerField(default=0)
    masters_universities_count = models.PositiveIntegerField(default=0)
    both_levels_universities_count = models.PositiveIntegerField(default=0)
    universities_with_courses_count = models.PositiveIntegerField(default=0)
    universities_with_requirements_count = models.PositiveIntegerField(default=0)
    universities_with_english_count = models.PositiveIntegerField(default=0)
    verified_logos_count = models.PositiveIntegerField(default=0)
    qs_matched_count = models.PositiveIntegerField(default=0)
    bachelors_courses_count = models.PositiveIntegerField(default=0)
    masters_courses_count = models.PositiveIntegerField(default=0)
    courses_total_count = models.PositiveIntegerField(default=0)
    courses_with_requirements_count = models.PositiveIntegerField(default=0)
    courses_with_ielts_count = models.PositiveIntegerField(default=0)
    courses_with_pte_count = models.PositiveIntegerField(default=0)
    courses_with_moi_count = models.PositiveIntegerField(default=0)
    courses_with_scholarships_count = models.PositiveIntegerField(default=0)
    courses_with_tuition_count = models.PositiveIntegerField(default=0)
    courses_with_intake_count = models.PositiveIntegerField(default=0)
    courses_with_sources_count = models.PositiveIntegerField(default=0)
    ranked_university_count = models.PositiveIntegerField(default=0)
    unranked_university_count = models.PositiveIntegerField(default=0)
    incomplete_record_count = models.PositiveIntegerField(default=0)
    unresolved_retry_queue_count = models.PositiveIntegerField(default=0)
    pending_verification_count = models.PositiveIntegerField(default=0)
    failed_collection_count = models.PositiveIntegerField(default=0)
    reconciliation_notes = models.TextField(blank=True, default='')
    last_reconciled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Country Discovery Coverage'
        verbose_name_plural = 'Country Discovery Coverage'

    @property
    def coverage_percent(self):
        if not self.authoritative_institution_count:
            return None
        return round((self.discovered_university_count / self.authoritative_institution_count) * 100, 1)

    def __str__(self):
        return f'{self.country.name}: {self.discovered_university_count} discovered'


class UniversityAlias(models.Model):
    """Alternative names, abbreviations, or former names mapped to one canonical University."""

    university = models.ForeignKey(
        University,
        on_delete=models.CASCADE,
        related_name='aliases',
    )
    alias_name = models.CharField(max_length=255, db_index=True)
    normalized_alias = models.CharField(max_length=255, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'University Alias'
        verbose_name_plural = 'University Aliases'
        constraints = [
            models.UniqueConstraint(
                fields=['university', 'normalized_alias'],
                name='unique_alias_per_university',
            ),
        ]

    def save(self, *args, **kwargs):
        self.alias_name = (self.alias_name or '').strip()
        self.normalized_alias = University.build_canonical_key(self.alias_name)
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.alias_name} -> {self.university.name}'


class DiscoveryJob(models.Model):
    """Audit record for country-level institution discovery runs."""

    STATUS_RUNNING = 'running'
    STATUS_SUCCESS = 'success'
    STATUS_PARTIAL = 'partial'
    STATUS_RESTRICTED = 'restricted'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_RUNNING, 'Running'),
        (STATUS_SUCCESS, 'Success'),
        (STATUS_PARTIAL, 'Partial'),
        (STATUS_RESTRICTED, 'Restricted / Credentials Required'),
        (STATUS_FAILED, 'Failed'),
    ]

    country = models.ForeignKey(
        Country,
        on_delete=models.CASCADE,
        related_name='discovery_jobs',
    )
    source_name = models.CharField(max_length=255)
    source_url = models.URLField(max_length=500, blank=True, default='')
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=STATUS_RUNNING)
    authoritative_total = models.PositiveIntegerField(null=True, blank=True)
    created_count = models.PositiveIntegerField(default=0)
    updated_count = models.PositiveIntegerField(default=0)
    duplicate_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)
    report_notes = models.TextField(blank=True, default='')
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at']
        verbose_name = 'Discovery Job'
        verbose_name_plural = 'Discovery Jobs'

    def __str__(self):
        return f'{self.country.name} ({self.source_name}) — {self.get_status_display()}'


class CrawlQueueTask(models.Model):
    """Persistent resumable crawl/enrichment queue with exponential retry and checkpoints."""

    TYPE_CATALOGUE = 'catalogue_sync'
    TYPE_DETAIL = 'detail_enrichment'
    TYPE_QS = 'qs_sync'
    TYPE_LOGO = 'logo_sync'
    TYPE_CHOICES = [
        (TYPE_CATALOGUE, 'Catalogue Discovery & Sync'),
        (TYPE_DETAIL, 'Course Detail Enrichment'),
        (TYPE_QS, 'QS Ranking Refresh'),
        (TYPE_LOGO, 'Logo Refresh'),
    ]

    STATUS_PENDING = 'pending'
    STATUS_RUNNING = 'in_progress'
    STATUS_COMPLETED = 'completed'
    STATUS_FAILED = 'failed'
    STATUS_BLOCKED = 'blocked'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_RUNNING, 'In Progress'),
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_FAILED, 'Failed'),
        (STATUS_BLOCKED, 'Blocked / Restricted'),
    ]

    country = models.ForeignKey(Country, null=True, blank=True, on_delete=models.CASCADE, related_name='crawl_queue_tasks')
    university = models.ForeignKey(University, null=True, blank=True, on_delete=models.CASCADE, related_name='crawl_queue_tasks')
    task_type = models.CharField(max_length=32, choices=TYPE_CHOICES, default=TYPE_CATALOGUE, db_index=True)
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    priority = models.PositiveSmallIntegerField(default=50, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=3)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    cursor_state = models.JSONField(default=dict, blank=True)
    result_summary = models.JSONField(default=dict, blank=True)
    last_error = models.TextField(blank=True, default='')
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['priority', 'created_at']
        indexes = [
            models.Index(fields=['status', 'task_type', 'priority']),
            models.Index(fields=['country', 'status']),
        ]
        verbose_name = 'Crawl Queue Task'
        verbose_name_plural = 'Crawl Queue Tasks'

    def __str__(self):
        target = self.university.name if self.university_id else (self.country.name if self.country_id else 'Global')
        return f'[{self.get_status_display()}] {target} ({self.get_task_type_display()})'


class UniversityAdmissionPolicy(models.Model):
    """
    Normalized, evidence-backed admission, Bangladesh qualification, English language,
    teaching language, and tuition schedule policy stored once and inherited across
    applicable courses (precedence: course > department/faculty > campus > degree_level > university).
    """

    SCOPE_UNIVERSITY = 'university'
    SCOPE_DEGREE = 'degree_level'
    SCOPE_CAMPUS = 'campus'
    SCOPE_FACULTY = 'faculty'
    SCOPE_DEPARTMENT = 'department'
    SCOPE_COURSE = 'course'
    POLICY_SCOPE_CHOICES = [
        (SCOPE_UNIVERSITY, 'University-wide'),
        (SCOPE_DEGREE, 'Degree Level'),
        (SCOPE_CAMPUS, 'Campus'),
        (SCOPE_FACULTY, 'Faculty'),
        (SCOPE_DEPARTMENT, 'Department'),
        (SCOPE_COURSE, 'Course Override'),
    ]

    TYPE_GENERAL_UG = 'general_ug'
    TYPE_GENERAL_PG = 'general_pg'
    TYPE_INTERNATIONAL = 'international'
    TYPE_BANGLADESH = 'bangladesh'
    TYPE_ENGLISH = 'english'
    TYPE_TEACHING_LANG = 'teaching_language'
    TYPE_TUITION = 'tuition_schedule'
    TYPE_EXEMPTIONS = 'exemptions'
    POLICY_TYPE_CHOICES = [
        (TYPE_GENERAL_UG, 'General Undergraduate'),
        (TYPE_GENERAL_PG, 'General Postgraduate'),
        (TYPE_INTERNATIONAL, 'International Admissions'),
        (TYPE_BANGLADESH, 'Bangladesh Qualification Policy'),
        (TYPE_ENGLISH, 'English Language Policy'),
        (TYPE_TEACHING_LANG, 'Teaching Language Policy'),
        (TYPE_TUITION, 'Tuition Schedule'),
        (TYPE_EXEMPTIONS, 'English / Academic Exemptions'),
    ]

    DEGREE_ALL = 'all'
    DEGREE_CHOICES = [
        (DEGREE_ALL, 'All Degrees'),
        (Course.DEGREE_BACHELORS, "Bachelor's"),
        (Course.DEGREE_MASTERS, "Master's"),
        (Course.DEGREE_DOCTORAL, 'Doctoral'),
    ]

    BD_THREE_YR_CHOICES = [
        ('unspecified', 'Not Published'),
        ('accepted', 'Accepted Directly'),
        ('accepted_with_masters', '3-Year Bachelor + Master Accepted'),
        ('pathway_required', 'Pre-Master / Qualifying Year Required'),
        ('not_accepted', 'Not Accepted for Direct Master Entry'),
    ]

    university = models.ForeignKey(University, on_delete=models.CASCADE, related_name='admission_policies')
    faculty = models.ForeignKey(Faculty, null=True, blank=True, on_delete=models.SET_NULL, related_name='admission_policies')
    campus = models.ForeignKey(Campus, null=True, blank=True, on_delete=models.SET_NULL, related_name='admission_policies')
    faculty_name = models.CharField(max_length=255, blank=True, default='', db_index=True)
    department_name = models.CharField(max_length=255, blank=True, default='')
    policy_scope = models.CharField(max_length=24, choices=POLICY_SCOPE_CHOICES, default=SCOPE_UNIVERSITY, db_index=True)
    policy_type = models.CharField(max_length=32, choices=POLICY_TYPE_CHOICES, default=TYPE_INTERNATIONAL, db_index=True)
    degree_level = models.CharField(max_length=20, choices=DEGREE_CHOICES, default=DEGREE_ALL, db_index=True)
    applicant_country = models.CharField(max_length=80, blank=True, default='International', db_index=True)
    effective_academic_year = models.CharField(max_length=32, blank=True, default='')
    intake_scope = models.CharField(max_length=120, blank=True, default='')

    # Academic & Bangladesh equivalency thresholds
    min_ssc_gpa = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    min_hsc_gpa = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    min_bachelor_cgpa = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    min_gpa_cgpa = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    grading_scale = models.CharField(max_length=120, blank=True, default='')
    accepted_qualification = models.CharField(max_length=255, blank=True, default='')
    bd_three_year_bachelor_policy = models.CharField(max_length=40, choices=BD_THREE_YR_CHOICES, default='unspecified')
    bd_four_year_bachelor_policy = models.CharField(max_length=40, default='unspecified')
    pathway_option = models.CharField(max_length=160, blank=True, default='')
    prerequisite_rules = models.TextField(blank=True, default='')

    # English & teaching language policy
    min_ielts_overall = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    min_ielts_listening = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    min_ielts_reading = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    min_ielts_writing = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    min_ielts_speaking = models.DecimalField(max_digits=3, decimal_places=1, null=True, blank=True)
    min_pte_overall = models.PositiveSmallIntegerField(null=True, blank=True)
    min_pte_band_notes = models.CharField(max_length=255, blank=True, default='')
    toefl_requirement = models.CharField(max_length=120, blank=True, default='')
    duolingo_requirement = models.CharField(max_length=120, blank=True, default='')
    topik_requirement = models.CharField(max_length=120, blank=True, default='')
    english_exemptions = models.TextField(blank=True, default='')
    moi_policy = models.CharField(max_length=32, blank=True, default='')
    teaching_language = models.CharField(max_length=32, blank=True, default='')

    # Fee schedule baseline (when university publishes fee by degree/faculty band)
    tuition_annual_fee = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    tuition_semester_fee = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    tuition_total_fee = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    tuition_currency = models.CharField(max_length=10, blank=True, default='')
    fee_period = models.CharField(max_length=40, blank=True, default='')

    # Provenance & governance
    applicable_exceptions = models.TextField(blank=True, default='')
    source_document = models.CharField(max_length=255, blank=True, default='')
    official_source_url = models.URLField(max_length=500, blank=True, default='')
    supporting_text = models.TextField(blank=True, default='')
    verification_date = models.DateField(null=True, blank=True)
    verification_status = models.CharField(max_length=32, blank=True, default='VERIFIED', db_index=True)
    rule_confidence = models.CharField(max_length=24, blank=True, default='verified')
    is_locked = models.BooleanField(default=False, help_text='Locks this policy record from automated overwrites.')
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['university__name', 'policy_scope', 'degree_level', 'policy_type']
        verbose_name = 'University Admission Policy'
        verbose_name_plural = 'University Admission Policies'
        indexes = [
            models.Index(fields=['university', 'is_active', 'degree_level']),
            models.Index(fields=['university', 'policy_type', 'applicant_country']),
        ]

    def __str__(self):
        return f'{self.university.name} · {self.get_policy_type_display()} ({self.degree_level} / {self.applicant_country})'

