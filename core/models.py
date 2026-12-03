from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models


phone_validator = RegexValidator(
    regex=r'^[0-9+\(\)\- ]{8,20}$',
    message='Enter a valid mobile number (8 to 20 characters using digits, +, -, spaces, or parentheses).',
)


def validate_ielts_half_step(value):
    """Ensure IELTS overall or band score is in 0.5 increments (e.g., 6.0, 6.5)."""
    if value is not None and (value * Decimal('2')) % 1 != 0:
        raise ValidationError('IELTS score must be in 0.5 increments (e.g. 6.0 or 6.5).')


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


class University(models.Model):
    """University profile linked to a Country."""

    country = models.ForeignKey(
        Country,
        on_delete=models.CASCADE,
        related_name='universities',
    )
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    campus_location = models.CharField(max_length=255)
    official_website = models.URLField(blank=True, default='')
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

    def __str__(self):
        return f'{self.name} ({self.country.short_label})'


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
    duration = models.CharField(
        max_length=100,
        blank=True,
        default='',
        help_text='Program duration, e.g. 3 years full-time.',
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

    def __str__(self):
        return f'{self.name} — {self.university.name}'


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
