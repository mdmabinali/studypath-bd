from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse

from .course_discovery import (
    FetchResult,
    _clamp_source_url,
    _extract_courses_from_listing_page,
    _same_domain,
    classify_degree_level,
    default_http_fetcher,
    registrable_domain,
    resolve_field_policy,
    run_university_discovery_sync,
    validate_public_https_url,
)
from .csv_import import execute_csv_import, validate_csv_import
from .eligibility import (
    UniversityMatchingService,
    evaluate_course_eligibility,
    evaluate_university_recommendation,
)
from .models import (
    AcademicRequirement,
    ApprovedCourseChange,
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
    FailedWebsiteCheck,
    FieldProvenance,
    FieldSyncPolicy,
    LockedFieldPolicy,
    MoiPolicy,
    OfficialSource,
    POLICY_AUTO_UPDATE,
    POLICY_LOCKED,
    POLICY_REQUIRE_APPROVAL,
    PendingCourseChange,
    RejectedCourseChange,
    RequirementTemplate,
    Scholarship,
    SourceCheckLog,
    SourceSyncRun,
    StudentProfile,
    SubjectTaxonomy,
    SynchronizationJob,
    SyncSettings,
    TuitionFee,
    University,
    UniversityAdmissionPolicy,
    UniversityAlias,
    UniversityRanking,
)
from .qs_rankings import sync_qs_rankings
from .services.ai_extractor import AiAssistedExtractor, normalize_korean_academic_text
from .services.university_discovery import (
    OfficialDomainVerificationService,
    UniversityDataCollector,
    UniversityDiscoveryService,
)


def valid_payload(**overrides):
    data = {
        'first_name': 'Tahmid',
        'last_name': 'Hasan',
        'mobile': '+8801711223344',
        'email': 'tahmid@example.com',
        'ssc_gpa': '4.85',
        'ssc_passing_year': '2020',
        'hsc_gpa': '4.75',
        'hsc_passing_year': '2022',
        'bachelor_cgpa': '',
        'bachelor_passing_year': '',
        'ielts_overall': '7.0',
    }
    data.update(overrides)
    return data


class Phase2StudentProfileTests(TestCase):
    """Automated tests for Phase 2 database persistence, validation, and session security."""

    def test_home_page_loads_cleanly_for_new_visitor(self):
        response = self.client.get(reverse('core:home'))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'core/index.html')
        self.assertIn('no-store', response.headers.get('Cache-Control', ''))
        self.assertContains(response, 'csrfmiddlewaretoken')
        self.assertContains(response, reverse('core:save_profile'))
        self.assertContains(response, reverse('core:current_profile'))
        self.assertContains(response, 'id="study-catalog-data"')
        self.assertNotContains(response, 'class="profile-access visible"')

        for marker in (
            'id="home"',
            'hero-complete',
            'id="profileAccess"',
            'id="form"',
            'id="firstName"',
            'id="lastName"',
            'id="formSubmitBtn"',
            'Explore Opportunities',
            'id="countries"',
            'id="universities"',
            'id="universityDetail"',
            'id="courseDetail"',
            'id="auto"',
        ):
            self.assertContains(response, marker)

        current_res = self.client.get(reverse('core:current_profile'))
        self.assertEqual(current_res.status_code, 200)
        self.assertEqual(current_res.json(), {'has_profile': False})

    def test_register_profile_persists_to_sqlite_and_navigates_to_countries(self):
        response = self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body['ok'])
        self.assertEqual(body['redirect_screen'], 'countries')
        self.assertEqual(body['profile']['study_level'], 'bachelors')
        self.assertEqual(body['profile']['name'], 'Tahmid Hasan')
        self.assertNotIn('id', body['profile'])

        self.assertEqual(StudentProfile.objects.count(), 1)
        saved = StudentProfile.objects.get()
        self.assertEqual(saved.first_name, 'Tahmid')
        self.assertEqual(saved.ssc_gpa, Decimal('4.85'))
        self.assertEqual(saved.hsc_gpa, Decimal('4.75'))
        self.assertEqual(saved.ielts_overall, Decimal('7.0'))
        self.assertIsNone(saved.bachelor_cgpa)
        self.assertIsNone(saved.bachelor_passing_year)
        self.assertEqual(self.client.session.get('student_profile_id'), saved.pk)

    def test_standard_post_without_ajax_redirects_to_countries_screen(self):
        response = self.client.post(reverse('core:save_profile'), data=valid_payload(), follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(StudentProfile.objects.count(), 1)
        self.assertContains(response, 'class="screen active" id="countries"')
        self.assertContains(response, 'class="profile-access visible"')

    def test_edit_profile_updates_same_record_and_persists_course_level_across_reload(self):
        create_res = self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(create_res.status_code, 200)
        initial_pk = StudentProfile.objects.get().pk

        reload_one = self.client.get(reverse('core:home'))
        self.assertContains(reload_one, 'class="profile-access visible"')
        self.assertContains(reload_one, 'value="Tahmid"')
        self.assertEqual(self.client.get(reverse('core:current_profile')).json()['study_level'], 'bachelors')

        update_res = self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(
                bachelor_cgpa='3.55',
                bachelor_passing_year='2025',
                ielts_overall='7.5',
            ),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(update_res.status_code, 200)
        self.assertEqual(StudentProfile.objects.count(), 1)

        updated = StudentProfile.objects.get()
        self.assertEqual(updated.pk, initial_pk)
        self.assertEqual(updated.bachelor_cgpa, Decimal('3.55'))
        self.assertEqual(updated.bachelor_passing_year, 2025)
        self.assertEqual(updated.ielts_overall, Decimal('7.5'))
        self.assertEqual(updated.study_level, 'masters')

        reload_two = self.client.get(reverse('core:home'))
        self.assertContains(reload_two, 'value="3.55"')
        self.assertContains(reload_two, 'value="2025"')
        current_json = self.client.get(reverse('core:current_profile')).json()
        self.assertEqual(current_json['study_level'], 'masters')
        self.assertEqual(current_json['bachelor_cgpa'], '3.55')
        self.assertEqual(current_json['ielts_overall'], '7.5')

    def test_bachelor_fields_must_both_be_provided_or_both_empty(self):
        res_only_cgpa = self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(bachelor_cgpa='3.40', bachelor_passing_year=''),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res_only_cgpa.status_code, 400)
        self.assertIn('bachelor_passing_year', res_only_cgpa.json()['errors'])
        self.assertEqual(StudentProfile.objects.count(), 0)

        res_only_year = self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(bachelor_cgpa='', bachelor_passing_year='2025'),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res_only_year.status_code, 400)
        self.assertIn('bachelor_cgpa', res_only_year.json()['errors'])
        self.assertEqual(StudentProfile.objects.count(), 0)

    def test_server_validation_rejects_invalid_numeric_ranges_and_years(self):
        invalid_cases = [
            ('ssc_gpa', {'ssc_gpa': '5.50'}),
            ('hsc_gpa', {'hsc_gpa': '-0.10'}),
            ('bachelor_cgpa', {'bachelor_cgpa': '4.25', 'bachelor_passing_year': '2025'}),
            ('ielts_overall', {'ielts_overall': '9.5'}),
            ('ielts_overall', {'ielts_overall': '6.3'}),
            ('ssc_passing_year', {'ssc_passing_year': '1975'}),
            ('hsc_passing_year', {'ssc_passing_year': '2022', 'hsc_passing_year': '2020'}),
            ('bachelor_passing_year', {
                'hsc_passing_year': '2022',
                'bachelor_cgpa': '3.50',
                'bachelor_passing_year': '2021',
            }),
            ('mobile', {'mobile': '--------'}),
        ]

        for expected_field, overrides in invalid_cases:
            res = self.client.post(
                reverse('core:save_profile'),
                data=valid_payload(**overrides),
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(res.status_code, 400, f'Expected 400 for {overrides}')
            self.assertIn(expected_field, res.json()['errors'], f'Missing error for {expected_field}')

        self.assertEqual(StudentProfile.objects.count(), 0)

    def test_csrf_protection_enforced_on_save_profile(self):
        csrf_client = Client(enforce_csrf_checks=True)
        res = csrf_client.post(reverse('core:save_profile'), data=valid_payload())
        self.assertEqual(res.status_code, 403)
        self.assertEqual(StudentProfile.objects.count(), 0)

    def test_session_profile_isolation_prevents_cross_visitor_access(self):
        client_a = Client()
        client_b = Client()

        res_a = client_a.post(
            reverse('core:save_profile'),
            data=valid_payload(first_name='Amina', email='amina@example.com'),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res_a.status_code, 200)
        profile_a = StudentProfile.objects.get(email='amina@example.com')

        self.assertEqual(client_b.get(reverse('core:current_profile')).json(), {'has_profile': False})
        home_b = client_b.get(reverse('core:home'))
        self.assertNotContains(home_b, 'Amina')
        self.assertNotContains(home_b, 'amina@example.com')

        res_b = client_b.post(
            reverse('core:save_profile'),
            data=valid_payload(id=str(profile_a.pk), first_name='Rafi', email='rafi@example.com'),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res_b.status_code, 200)
        self.assertEqual(StudentProfile.objects.count(), 2)

        profile_a.refresh_from_db()
        self.assertEqual(profile_a.first_name, 'Amina')
        self.assertEqual(profile_a.email, 'amina@example.com')

    def test_stale_session_profile_id_recovers_gracefully(self):
        self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        StudentProfile.objects.all().delete()

        res = self.client.get(reverse('core:current_profile'))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {'has_profile': False})
        self.assertIsNone(self.client.session.get('student_profile_id'))


class Phase3CatalogAndAdminTests(TestCase):
    """Automated tests for database-driven Countries, Universities, Courses, and Admin security."""

    def test_seeded_demo_catalog_contains_six_countries_and_uninvented_demo_records(self):
        expected_countries = [
            'Australia',
            'United Kingdom',
            'Canada',
            'New Zealand',
            'Malaysia',
            'South Korea',
        ]
        self.assertEqual(list(Country.objects.values_list('name', flat=True)), expected_countries)
        self.assertEqual(University.objects.count(), 12)
        self.assertEqual(Course.objects.count(), 24)
        self.assertEqual(Course.objects.filter(degree_level=Course.DEGREE_BACHELORS).count(), 12)
        self.assertEqual(Course.objects.filter(degree_level=Course.DEGREE_MASTERS).count(), 12)

        # Demo records must remain labeled as demo without invented fees, rankings, or requirements
        for uni in University.objects.all():
            self.assertTrue(uni.is_demo)
            self.assertIsNone(uni.qs_ranking)
            self.assertEqual(uni.official_website, '')

        for course in Course.objects.all():
            self.assertTrue(course.is_demo)
            self.assertIsNone(course.tuition_fee)
            self.assertIsNone(course.min_ielts_overall)
            self.assertEqual(course.scholarship_details, '')

    def test_catalog_endpoint_and_home_reflect_database_changes_without_student_pii(self):
        # Create a private student profile first to ensure catalog never exposes student PII
        self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(first_name='PrivateStudent', email='secret-student@example.com'),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        australia = Country.objects.get(name='Australia')
        uni = University.objects.create(
            country=australia,
            name='UNSW Sydney',
            slug='unsw-sydney',
            campus_location='Kensington, Sydney, New South Wales',
            official_website='https://www.unsw.edu.au',
            qs_ranking=19,
            qs_ranking_year=2026,
            last_verified_date=date(2026, 12, 1),
            is_demo=False,
        )
        Course.objects.create(
            university=uni,
            name='Bachelor of Engineering (Honours)',
            degree_level=Course.DEGREE_BACHELORS,
            tuition_fee=Decimal('54000.00'),
            currency='AUD',
            tuition_academic_year='2026',
            duration='4 years',
            intake='February / September',
            min_ielts_overall=Decimal('6.5'),
            min_ielts_writing=Decimal('6.0'),
            min_gpa_cgpa=Decimal('4.00'),
            grading_scale='out of 5.00 (HSC)',
            academic_background_requirements='Higher Mathematics and Physics',
            scholarship_details='International Scientia Coursework Scholarship',
            official_source_url='https://www.unsw.edu.au/study/undergraduate',
            verification_date=date(2026, 12, 1),
            is_demo=False,
        )
        # Inactive course must not be exposed publicly
        Course.objects.create(
            university=uni,
            name='Hidden Draft Program',
            degree_level=Course.DEGREE_BACHELORS,
            is_active=False,
        )

        catalog_res = self.client.get(reverse('core:catalog'))
        self.assertEqual(catalog_res.status_code, 200)
        self.assertNotContains(catalog_res, 'secret-student@example.com')
        self.assertNotContains(catalog_res, 'PrivateStudent')
        self.assertNotContains(catalog_res, 'Hidden Draft Program')

        payload = catalog_res.json()
        unsw = next(u for u in payload['universities'] if u['id'] == 'unsw-sydney')
        self.assertEqual(unsw['qs_ranking'], 19)
        self.assertEqual(unsw['qs_ranking_year'], 2026)
        self.assertFalse(unsw['is_demo'])
        self.assertEqual(len(unsw['courses']), 1)
        course = unsw['courses'][0]
        self.assertEqual(course['tuition_fee'], '54,000.00')
        self.assertEqual(course['currency'], 'AUD')
        self.assertEqual(course['min_ielts_overall'], '6.5')
        self.assertEqual(course['min_ielts_writing'], '6.0')
        self.assertEqual(course['min_gpa_cgpa'], '4.00')

        home_res = self.client.get(reverse('core:home'))
        self.assertEqual(home_res.status_code, 200)
        self.assertContains(home_res, 'id="study-catalog-data"')
        anon_home = self.client_class().get(reverse('core:home'))
        self.assertNotContains(anon_home, 'PrivateStudent')
        uni_detail_res = self.client.get(reverse('core:university_detail_api', kwargs={'slug': 'unsw-sydney'}))
        self.assertContains(uni_detail_res, 'UNSW Sydney')
        self.assertContains(uni_detail_res, 'Bachelor of Engineering (Honours)')

    def test_course_allows_blank_unknown_fields_and_validates_ielts_step(self):
        malaysia = Country.objects.get(name='Malaysia')
        uni = University.objects.create(
            country=malaysia,
            name='Sample Test University',
            slug='sample-test-university',
            campus_location='Kuala Lumpur',
        )
        minimal_course = Course(
            university=uni,
            name='Bachelor of Information Systems',
            degree_level=Course.DEGREE_BACHELORS,
        )
        minimal_course.full_clean()
        minimal_course.save()
        self.assertIsNone(minimal_course.tuition_fee)
        self.assertIsNone(minimal_course.min_ielts_overall)

        invalid_course = Course(
            university=uni,
            name='Invalid IELTS Program',
            degree_level=Course.DEGREE_MASTERS,
            min_ielts_overall=Decimal('6.3'),
        )
        with self.assertRaises(ValidationError):
            invalid_course.full_clean()

    def test_admin_access_requires_authorized_staff_and_supports_crud(self):
        User = get_user_model()
        regular_user = User.objects.create_user(username='student1', password='Password123!')
        staff_user = User.objects.create_superuser(
            username='admin1',
            email='admin1@example.com',
            password='AdminPassword123!',
        )

        # Anonymous user cannot access university or course admin pages
        anon_res = self.client.get(reverse('admin:core_university_changelist'))
        self.assertEqual(anon_res.status_code, 302)
        self.assertIn('/admin/login/', anon_res.url)

        # Non-staff user cannot access admin CRUD
        non_staff_client = Client()
        non_staff_client.force_login(regular_user)
        self.assertEqual(non_staff_client.get(reverse('admin:core_university_changelist')).status_code, 302)
        self.assertEqual(non_staff_client.get(reverse('admin:core_course_add')).status_code, 302)
        self.assertEqual(non_staff_client.get(reverse('admin:core_studentprofile_changelist')).status_code, 302)

        # Authorized staff/superuser can add, view, and update universities and courses
        staff_client = Client()
        staff_client.force_login(staff_user)
        self.assertEqual(staff_client.get(reverse('admin:core_university_changelist')).status_code, 200)
        self.assertEqual(staff_client.get(reverse('admin:core_course_changelist')).status_code, 200)

        canada = Country.objects.get(name='Canada')
        add_uni_res = staff_client.post(
            reverse('admin:core_university_add'),
            data={
                'country': canada.pk,
                'name': 'McGill University',
                'slug': 'mcgill-university',
                'campus_location': 'Montreal, Quebec',
                'official_website': 'https://www.mcgill.ca',
                'qs_ranking': '29',
                'qs_ranking_year': '2026',
                'last_verified_date': '2026-12-01',
                'is_active': 'on',
                'field_sync_policies-TOTAL_FORMS': '0',
                'field_sync_policies-INITIAL_FORMS': '0',
                'field_sync_policies-MIN_NUM_FORMS': '0',
                'field_sync_policies-MAX_NUM_FORMS': '1000',
                'courses-TOTAL_FORMS': '0',
                'courses-INITIAL_FORMS': '0',
                'courses-MIN_NUM_FORMS': '0',
                'courses-MAX_NUM_FORMS': '1000',
            },
        )
        self.assertEqual(add_uni_res.status_code, 302)
        mcgill = University.objects.get(slug='mcgill-university')

        add_course_res = staff_client.post(
            reverse('admin:core_course_add'),
            data={
                'university': mcgill.pk,
                'name': 'MSc Computer Science',
                'degree_level': Course.DEGREE_MASTERS,
                'tuition_fee': '',
                'currency': '',
                'tuition_academic_year': '',
                'duration': '2 years',
                'intake': 'September',
                'min_ielts_overall': '6.5',
                'min_ielts_listening': '',
                'min_ielts_reading': '',
                'min_ielts_writing': '',
                'min_ielts_speaking': '',
                'min_gpa_cgpa': '',
                'grading_scale': '',
                'academic_background_requirements': '',
                'scholarship_details': '',
                'official_source_url': '',
                'verification_date': '',
                'sync_update_policy': '',
                'is_active': 'on',
                'field_sync_policies-TOTAL_FORMS': '0',
                'field_sync_policies-INITIAL_FORMS': '0',
                'field_sync_policies-MIN_NUM_FORMS': '0',
                'field_sync_policies-MAX_NUM_FORMS': '1000',
            },
        )
        self.assertEqual(add_course_res.status_code, 302)
        self.assertTrue(Course.objects.filter(university=mcgill, name='MSc Computer Science').exists())


class Phase3BAdminCSVAndBulkTests(TestCase):
    """Tests for Admin bulk CSV import, duplicate action, requirement templates, and rollback."""

    def setUp(self):
        User = get_user_model()
        self.regular_user = User.objects.create_user(username='regular', password='Password123!')
        self.staff_user = User.objects.create_superuser(
            username='admin_csv',
            email='admin_csv@example.com',
            password='AdminPassword123!',
        )
        self.staff_client = Client()
        self.staff_client.force_login(self.staff_user)
        self.melbourne = University.objects.get(slug='melbourne')

    def _csv_file(self, content, name='courses.csv'):
        return SimpleUploadedFile(name, content.encode('utf-8'), content_type='text/csv')

    def test_csv_template_and_import_endpoints_require_authorized_staff(self):
        template_url = reverse('admin:core_course_csv_template')
        import_url = reverse('admin:core_course_import_csv')

        self.assertEqual(self.client.get(template_url).status_code, 302)
        self.assertEqual(self.client.get(import_url).status_code, 302)

        non_staff = Client()
        non_staff.force_login(self.regular_user)
        self.assertEqual(non_staff.get(template_url).status_code, 302)
        self.assertEqual(non_staff.get(import_url).status_code, 302)

        res = self.staff_client.get(template_url)
        self.assertEqual(res.status_code, 200)
        self.assertIn('text/csv', res['Content-Type'])
        body = res.content.decode('utf-8-sig')
        for col in (
            'course_name',
            'degree_level',
            'tuition_fee',
            'currency',
            'min_ielts_overall',
            'min_gpa_cgpa',
            'intake',
            'duration',
        ):
            self.assertIn(col, body)

    def test_invalid_uploaded_files_are_rejected(self):
        import_url = reverse('admin:core_course_import_csv')

        # Corrupt .xlsx content
        res_xlsx = self.staff_client.post(
            import_url,
            data={
                'step': 'preview',
                'university': self.melbourne.pk,
                'import_mode': 'create_only',
                'csv_file': SimpleUploadedFile('courses.xlsx', b'not-csv', content_type='application/octet-stream'),
            },
        )
        self.assertEqual(res_xlsx.status_code, 200)
        self.assertContains(res_xlsx, 'Invalid Excel (.xlsx) workbook file.')

        # Wrong file extension (.txt)
        res_txt = self.staff_client.post(
            import_url,
            data={
                'step': 'preview',
                'university': self.melbourne.pk,
                'import_mode': 'create_only',
                'csv_file': SimpleUploadedFile('courses.txt', b'not-csv', content_type='text/plain'),
            },
        )
        self.assertEqual(res_txt.status_code, 200)
        self.assertContains(res_txt, 'Invalid file type')

        # Binary content inside .csv
        res_bin = self.staff_client.post(
            import_url,
            data={
                'step': 'preview',
                'university': self.melbourne.pk,
                'import_mode': 'create_only',
                'csv_file': SimpleUploadedFile('bad.csv', b'col1\x00col2', content_type='text/csv'),
            },
        )
        self.assertEqual(res_bin.status_code, 200)
        self.assertContains(res_bin, 'Invalid CSV content')

        # Oversized CSV (> 2 MB)
        oversized = b'course_name,degree_level\n' + (b'A,Bachelors\n' * 200000)
        res_big = self.staff_client.post(
            import_url,
            data={
                'step': 'preview',
                'university': self.melbourne.pk,
                'import_mode': 'create_only',
                'csv_file': SimpleUploadedFile('big.csv', oversized, content_type='text/csv'),
            },
        )
        self.assertEqual(res_big.status_code, 200)
        self.assertContains(res_big, '2 MB maximum size limit')

    def test_csv_preview_and_atomic_import_preserve_blank_as_unknown_not_zero(self):
        import_url = reverse('admin:core_course_import_csv')
        initial_count = Course.objects.filter(university=self.melbourne).count()

        csv_content = (
            'course_name,program_code,degree_level,tuition_fee,currency,min_ielts_overall,min_gpa_cgpa,grading_scale,intake,duration\n'
            "Bachelor of Design,BDES-01,Bachelor's,42000,AUD,6.5,4.20,out of 5.00 (HSC),February / July,3 years\n"
            "Master of Cyber Security,MCY-01,Master's,,,,,,,\n"
        )

        # Step 1: Preview must NOT save anything yet
        preview_res = self.staff_client.post(
            import_url,
            data={
                'step': 'preview',
                'university': self.melbourne.pk,
                'import_mode': 'create_only',
                'csv_file': self._csv_file(csv_content),
            },
        )
        self.assertEqual(preview_res.status_code, 200)
        self.assertContains(preview_res, 'Bachelor of Design')
        self.assertContains(preview_res, 'Master of Cyber Security')
        self.assertContains(preview_res, 'Confirm &amp; Import 2 Course(s)')
        self.assertEqual(Course.objects.filter(university=self.melbourne).count(), initial_count)

        # Step 2: Confirm import
        confirm_token = preview_res.context['confirm_token']
        confirm_res = self.staff_client.post(
            import_url,
            data={
                'step': 'confirm',
                'confirm_token': confirm_token,
            },
        )
        self.assertEqual(confirm_res.status_code, 302)
        self.assertEqual(Course.objects.filter(university=self.melbourne).count(), initial_count + 2)

        bdes = Course.objects.get(university=self.melbourne, program_code='BDES-01')
        self.assertEqual(bdes.tuition_fee, Decimal('42000.00'))
        self.assertEqual(bdes.min_ielts_overall, Decimal('6.5'))
        self.assertFalse(bdes.is_demo)

        # Blank cells on Master of Cyber Security MUST remain None (unknown), never 0
        mcy = Course.objects.get(university=self.melbourne, program_code='MCY-01')
        self.assertIsNone(mcy.tuition_fee)
        self.assertIsNone(mcy.min_ielts_overall)
        self.assertIsNone(mcy.min_gpa_cgpa)
        self.assertEqual(mcy.currency, '')

    def test_duplicate_handling_and_distinct_program_codes(self):
        # Distinct program codes with the exact same name must NOT be merged
        csv_distinct_codes = (
            'course_name,program_code,degree_level,tuition_fee,currency\n'
            "Bachelor of Commerce,BCOM-ACC,Bachelor's,44000,AUD\n"
            "Bachelor of Commerce,BCOM-FIN,Bachelor's,45000,AUD\n"
        )
        summary = execute_csv_import(csv_distinct_codes, self.melbourne, import_mode='create_only')
        self.assertEqual(summary['created_count'], 2)
        self.assertTrue(Course.objects.filter(university=self.melbourne, program_code='BCOM-ACC').exists())
        self.assertTrue(Course.objects.filter(university=self.melbourne, program_code='BCOM-FIN').exists())

        # Re-importing same code in create_only mode must fail preview
        preview_dup = validate_csv_import(csv_distinct_codes, self.melbourne, import_mode='create_only')
        self.assertFalse(preview_dup['can_import'])
        self.assertEqual(preview_dup['summary']['error_count'], 2)

        # Duplicate rows inside the same CSV must fail preview
        csv_intra_dup = (
            'course_name,program_code,degree_level\n'
            "Bachelor of Arts,BA-01,Bachelor's\n"
            "Bachelor of Arts,BA-01,Bachelor's\n"
        )
        preview_intra = validate_csv_import(csv_intra_dup, self.melbourne, import_mode='create_only')
        self.assertFalse(preview_intra['can_import'])
        self.assertIn('Duplicate course inside CSV', preview_intra['rows'][1]['errors'][0])

    def test_explicit_update_mode_updates_existing_and_preserves_blanks(self):
        existing = Course.objects.create(
            university=self.melbourne,
            name='Bachelor of Biomedicine',
            program_code='BBIO-01',
            degree_level=Course.DEGREE_BACHELORS,
            tuition_fee=Decimal('46000.00'),
            currency='AUD',
            min_ielts_overall=Decimal('6.5'),
            verification_date=date(2026, 10, 1),
            is_demo=False,
        )

        # Blank tuition_fee & blank verification_date must preserve existing values; new intake & new IELTS update
        csv_update = (
            'course_name,program_code,degree_level,tuition_fee,currency,min_ielts_overall,intake\n'
            "Bachelor of Biomedicine,BBIO-01,Bachelor's,,,7.0,February / July\n"
        )
        preview = validate_csv_import(csv_update, self.melbourne, import_mode='update_existing')
        self.assertTrue(preview['can_import'])
        self.assertEqual(preview['summary']['update_count'], 1)
        self.assertTrue(any('previously verified' in w for w in preview['rows'][0]['warnings']))

        summary = execute_csv_import(csv_update, self.melbourne, import_mode='update_existing')
        self.assertEqual(summary['updated_count'], 1)

        existing.refresh_from_db()
        self.assertEqual(existing.tuition_fee, Decimal('46000.00'))
        self.assertEqual(existing.verification_date, date(2026, 10, 1))
        self.assertEqual(existing.min_ielts_overall, Decimal('7.0'))
        self.assertEqual(existing.intake, 'February / July')

    def test_atomic_rollback_saves_zero_courses_when_validation_or_db_save_fails(self):
        initial_count = Course.objects.filter(university=self.melbourne).count()

        # One valid row + one invalid IELTS row -> zero saved
        bad_csv = (
            'course_name,degree_level,min_ielts_overall\n'
            "Bachelor of Nursing,Bachelor's,7.0\n"
            "Master of Nursing,Master's,6.3\n"
        )
        with self.assertRaises(ValidationError):
            execute_csv_import(bad_csv, self.melbourne, import_mode='create_only')
        self.assertEqual(Course.objects.filter(university=self.melbourne).count(), initial_count)

        # Simulate unexpected error during save of second row -> first row must roll back atomically
        good_two_rows = (
            'course_name,program_code,degree_level\n'
            "Bachelor of Music,BMUS-1,Bachelor's\n"
            "Bachelor of Law,BLAW-1,Bachelor's\n"
        )
        original_save = Course.save

        def fail_on_second(course_self, *args, **kwargs):
            if course_self.program_code == 'BLAW-1':
                raise ValidationError('Simulated failure on row 2')
            return original_save(course_self, *args, **kwargs)

        with patch.object(Course, 'save', autospec=True, side_effect=fail_on_second):
            with self.assertRaises(ValidationError):
                execute_csv_import(good_two_rows, self.melbourne, import_mode='create_only')

        self.assertFalse(Course.objects.filter(university=self.melbourne, program_code='BMUS-1').exists())
        self.assertEqual(Course.objects.filter(university=self.melbourne).count(), initial_count)

    def test_duplicate_course_action_opens_unsaved_form_without_saving_original_or_copy(self):
        source = Course.objects.create(
            university=self.melbourne,
            name='Bachelor of Architecture',
            program_code='BARC-01',
            degree_level=Course.DEGREE_BACHELORS,
            tuition_fee=Decimal('41000.00'),
            currency='AUD',
            min_ielts_overall=Decimal('6.5'),
            verification_date=date(2026, 11, 1),
            is_demo=False,
        )
        count_before = Course.objects.count()

        # Per-row Duplicate link renders unsaved Add Course form
        res = self.staff_client.get(f"{reverse('admin:core_course_add')}?duplicate_from={source.pk}")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'value="Bachelor of Architecture (Copy)"')
        self.assertContains(res, 'value="41000.00"')
        self.assertEqual(Course.objects.count(), count_before)

        # Bulk duplicate action redirects to unsaved Add Course form
        action_res = self.staff_client.post(
            reverse('admin:core_course_changelist'),
            data={
                'action': 'duplicate_selected_course',
                '_selected_action': [str(source.pk)],
            },
        )
        self.assertEqual(action_res.status_code, 302)
        self.assertIn(f'duplicate_from={source.pk}', action_res.url)
        self.assertEqual(Course.objects.count(), count_before)

    def test_requirement_template_and_bulk_actions_work_safely(self):
        tmpl = RequirementTemplate.objects.create(
            name='Melbourne UG Standard 2026',
            degree_level=Course.DEGREE_BACHELORS,
            min_ielts_overall=Decimal('6.5'),
            min_ielts_writing=Decimal('6.0'),
            min_gpa_cgpa=Decimal('4.00'),
            grading_scale='out of 5.00 (HSC)',
            academic_background_requirements='HSC passed in relevant stream',
            verification_date=date(2026, 12, 1),
        )
        c1 = Course.objects.create(
            university=self.melbourne,
            name='Bachelor of Agriculture',
            program_code='BAGR-1',
            degree_level=Course.DEGREE_BACHELORS,
            is_demo=False,
        )
        c2_verified = Course.objects.create(
            university=self.melbourne,
            name='Bachelor of Engineering Tech',
            program_code='BENG-1',
            degree_level=Course.DEGREE_BACHELORS,
            min_ielts_overall=Decimal('7.0'),
            is_demo=False,
        )
        c3_masters = Course.objects.create(
            university=self.melbourne,
            name='Master of Agriculture',
            program_code='MAGR-1',
            degree_level=Course.DEGREE_MASTERS,
            is_demo=False,
        )

        # Applying UG template to a Master's course must be blocked
        mismatch_res = self.staff_client.post(
            reverse('admin:core_course_changelist'),
            data={
                'action': 'apply_requirement_template',
                'apply_confirm': '1',
                '_selected_action': [str(c1.pk), str(c3_masters.pk)],
                'requirement_template': tmpl.pk,
                'confirm_genuinely_shared': 'on',
            },
        )
        self.assertEqual(mismatch_res.status_code, 200)
        self.assertContains(mismatch_res, 'Degree level mismatch')
        c1.refresh_from_db()
        self.assertIsNone(c1.min_ielts_overall)

        # Applying UG template to UG courses with overwrite_existing=False preserves c2's 7.0 IELTS
        apply_res = self.staff_client.post(
            reverse('admin:core_course_changelist'),
            data={
                'action': 'apply_requirement_template',
                'apply_confirm': '1',
                '_selected_action': [str(c1.pk), str(c2_verified.pk)],
                'requirement_template': tmpl.pk,
                'confirm_genuinely_shared': 'on',
            },
        )
        self.assertEqual(apply_res.status_code, 302)
        c1.refresh_from_db()
        c2_verified.refresh_from_db()
        self.assertEqual(c1.min_ielts_overall, Decimal('6.5'))
        self.assertEqual(c1.min_gpa_cgpa, Decimal('4.00'))
        self.assertEqual(c2_verified.min_ielts_overall, Decimal('7.0'))

        # Search and degree_level filter work in CourseAdmin changelist
        search_res = self.staff_client.get(
            reverse('admin:core_course_changelist'),
            {'q': 'Agriculture', 'degree_level__exact': Course.DEGREE_BACHELORS},
        )
        self.assertEqual(search_res.status_code, 200)
        self.assertContains(search_res, 'Bachelor of Agriculture')
        self.assertNotContains(search_res, 'Master of Agriculture')

        # Bulk mark inactive
        self.staff_client.post(
            reverse('admin:core_course_changelist'),
            data={
                'action': 'mark_courses_inactive',
                '_selected_action': [str(c1.pk)],
            },
        )
        c1.refresh_from_db()
        self.assertFalse(c1.is_active)


class Phase4CourseDiscoveryAndSyncTests(TestCase):
    """Automated tests using mocked HTTP responses (no live site bulk crawling)."""

    def setUp(self):
        User = get_user_model()
        self.staff_user = User.objects.create_superuser(
            username='sync_admin',
            email='sync_admin@example.com',
            password='AdminPassword123!',
        )
        self.staff_client = Client()
        self.staff_client.force_login(self.staff_user)

        self.australia = Country.objects.get(name='Australia')
        # Add university with only Country, Name, and Official Website (blank catalogue URL)
        self.murdoch = University.objects.create(
            country=self.australia,
            name='Murdoch University',
            official_website='https://www.murdoch.edu.au/',
            auto_sync_enabled=True,
            is_demo=False,
        )

    def _make_mock_fetcher(self, pages):
        def _fetcher(url):
            clean = url.rstrip('/')
            if url in pages:
                return pages[url]
            if clean in pages:
                return pages[clean]
            if clean + '/' in pages:
                return pages[clean + '/']
            return FetchResult(url=url, status=404, error='Not Found')

        return _fetcher

    def _sample_murdoch_pages(self, tuition='36,730', include_honours=True):
        honours_html = (
            '<html><head><title>Bachelor of Science Honours | Murdoch</title></head><body>'
            '<h1>Bachelor of Science Honours</h1>'
            '<script>function getTitle(){return "Bachelor of Science Honours";}'
            'function getCourseCode(){return "H1257";}</script>'
            '<p>Full time duration: 1</p>'
            '<p>First year fee (international): 2026 $9,101</p>'
            '</body></html>'
        )
        pages = {
            'https://www.murdoch.edu.au/robots.txt': FetchResult(
                url='https://www.murdoch.edu.au/robots.txt',
                status=200,
                body='User-agent: *\nAllow: /\n',
            ),
            'https://www.murdoch.edu.au': FetchResult(
                url='https://www.murdoch.edu.au',
                status=200,
                body=(
                    '<html><body><nav>'
                    '<a href="/about">About</a>'
                    '<a href="/study/courses">Courses</a>'
                    '</nav></body></html>'
                ),
            ),
            'https://www.murdoch.edu.au/study/courses': FetchResult(
                url='https://www.murdoch.edu.au/study/courses',
                status=200,
                body=(
                    '<html><body><h1>Find a course</h1>'
                    '<a href="/study/courses/study-areas/information-technology">IT Study Area</a>'
                    '<a href="/study/courses?page=2" rel="next">Next Page</a>'
                    '</body></html>'
                ),
            ),
            'https://www.murdoch.edu.au/study/courses?page=2': FetchResult(
                url='https://www.murdoch.edu.au/study/courses?page=2',
                status=200,
                body=(
                    '<html><body>'
                    '<a href="/course/postgraduate/m1220">Master of Information Technology</a>'
                    '<a href="/course/postgraduate/c1109">Graduate Certificate in IT</a>'
                    '</body></html>'
                ),
            ),
            'https://www.murdoch.edu.au/study/courses/study-areas/information-technology': FetchResult(
                url='https://www.murdoch.edu.au/study/courses/study-areas/information-technology',
                status=200,
                body=(
                    '<html><body><h1>Information Technology</h1>'
                    '<a href="/course/undergraduate/b1390">Bachelor of Information Technology</a>'
                    + ('<a href="/course/honours/h1257">Bachelor of Science Honours</a>' if include_honours else '')
                    + '<a href="/course/research/d1059">Doctor of Philosophy</a>'
                    '</body></html>'
                ),
            ),
            'https://www.murdoch.edu.au/course/undergraduate/b1390': FetchResult(
                url='https://www.murdoch.edu.au/course/undergraduate/b1390',
                status=200,
                body=(
                    '<html><head><title>Bachelor of Information Technology</title></head><body>'
                    '<h1>Bachelor of Information Technology</h1>'
                    '<script>function getTitle(){return "Bachelor of Information Technology";}'
                    'function getCourseCode(){return "B1390";}'
                    'function getCricos(){return "102605M";}</script>'
                    '<p>Full time duration: 3</p>'
                    '<p>Campus: Perth</p>'
                    '<p>Intake: February / July</p>'
                    f'<p>First year fee (international): 2026 ${tuition}</p>'
                    '<p>IELTS overall 6.0 with no individual band less than 6.0.</p>'
                    '<p>Minimum academic requirement: Minimum GPA 3.50 out of 5.00 in HSC or equivalent.</p>'
                    '<p>International Scholarship: International Welcome Scholarship 20% tuition reduction.</p>'
                    '</body></html>'
                ),
            ),
            'https://www.murdoch.edu.au/course/postgraduate/m1220': FetchResult(
                url='https://www.murdoch.edu.au/course/postgraduate/m1220',
                status=200,
                body=(
                    '<html><head><title>Master of Information Technology</title>'
                    '<script type="application/ld+json">'
                    '{"@type": "Course", "name": "Master of Information Technology", '
                    '"courseCode": "M1220", "timeRequired": "2 years full-time", '
                    '"offers": {"price": "36730", "priceCurrency": "AUD"}}'
                    '</script></head><body>'
                    '<h1>Master of Information Technology</h1>'
                    '<p>Campus: Perth</p>'
                    '<p>Intake: February / July</p>'
                    '<p>IELTS overall 6.5 with no band less than 6.0.</p>'
                    '</body></html>'
                ),
            ),
            'https://www.murdoch.edu.au/course/postgraduate/c1109': FetchResult(
                url='https://www.murdoch.edu.au/course/postgraduate/c1109',
                status=200,
                body='<html><body><h1>Graduate Certificate in Information Technology</h1></body></html>',
            ),
            'https://www.murdoch.edu.au/course/research/d1059': FetchResult(
                url='https://www.murdoch.edu.au/course/research/d1059',
                status=200,
                body='<html><body><h1>Doctor of Philosophy</h1></body></html>',
            ),
        }
        if include_honours:
            pages['https://www.murdoch.edu.au/course/honours/h1257'] = FetchResult(
                url='https://www.murdoch.edu.au/course/honours/h1257',
                status=200,
                body=honours_html,
            )
        return pages

    def test_discovery_creates_reviewable_drafts_and_never_publishes_automatically(self):
        pages = self._sample_murdoch_pages()
        run = run_university_discovery_sync(
            university=self.murdoch,
            fetcher=self._make_mock_fetcher(pages),
            max_pages=25,
            request_delay=0.0,
        )

        self.murdoch.refresh_from_db()
        self.assertEqual(self.murdoch.course_catalogue_url, 'https://www.murdoch.edu.au/study/courses')
        self.assertEqual(run.status, SourceSyncRun.STATUS_SUCCESS)
        self.assertEqual(run.discovered_count, 3)  # B1390, H1257, M1220
        self.assertEqual(run.imported_drafts_count, 3)
        self.assertGreaterEqual(run.skipped_count, 1)  # Graduate Certificate skipped; study areas/PhD skipped

        # All discovered courses MUST be drafts (is_approved=False, is_active=False)
        murdoch_courses = Course.objects.filter(university=self.murdoch)
        self.assertEqual(murdoch_courses.count(), 3)
        self.assertTrue(all(not c.is_approved and not c.is_active for c in murdoch_courses))

        b1390 = murdoch_courses.get(program_code='B1390')
        self.assertEqual(b1390.degree_level, Course.DEGREE_BACHELORS)
        self.assertEqual(b1390.tuition_fee, Decimal('36730.00'))
        self.assertEqual(b1390.currency, 'AUD')
        self.assertEqual(b1390.tuition_academic_year, '2026')
        self.assertEqual(b1390.min_ielts_overall, Decimal('6.0'))
        self.assertEqual(b1390.min_ielts_listening, Decimal('6.0'))
        self.assertEqual(b1390.min_gpa_cgpa, Decimal('3.50'))
        self.assertEqual(b1390.grading_scale, 'out of 5.00')
        self.assertIn('International Welcome Scholarship', b1390.scholarship_details)

        # Unapproved drafts MUST NOT appear on public /catalog/
        catalog = self.client.get(reverse('core:catalog')).json()
        murdoch_cat = next((u for u in catalog['universities'] if u['id'] == self.murdoch.slug), None)
        self.assertIsNotNone(murdoch_cat)
        self.assertEqual(murdoch_cat['courses'], [])

    def test_bulk_draft_approval_and_daily_sync_change_detection_and_missing_page_preservation(self):
        pages = self._sample_murdoch_pages()
        run_university_discovery_sync(
            university=self.murdoch,
            fetcher=self._make_mock_fetcher(pages),
            max_pages=25,
            request_delay=0.0,
        )

        draft_pks = list(
            CourseSyncDraft.objects.filter(university=self.murdoch, status=CourseSyncDraft.STATUS_PENDING)
            .values_list('pk', flat=True)
        )
        self.assertEqual(len(draft_pks), 3)

        # Staff approves all drafts via Admin bulk action
        approve_res = self.staff_client.post(
            reverse('admin:core_coursesyncdraft_changelist'),
            data={
                'action': 'approve_selected_drafts',
                '_selected_action': [str(pk) for pk in draft_pks],
            },
        )
        self.assertEqual(approve_res.status_code, 302)
        self.assertEqual(Course.objects.filter(university=self.murdoch, is_approved=True, is_active=True).count(), 3)

        # Daily sync runs next day: B1390 fee changed to 38,500 AND H1257 page disappeared (404)
        updated_pages = self._sample_murdoch_pages(tuition='38,500', include_honours=False)
        with patch('core.course_discovery.default_http_fetcher', side_effect=self._make_mock_fetcher(updated_pages)):
            call_command('sync_universities', university=self.murdoch.slug, max_pages=25)

        # Old verified tuition fee MUST remain preserved until proposed update is approved!
        b1390 = Course.objects.get(university=self.murdoch, program_code='B1390')
        self.assertEqual(b1390.tuition_fee, Decimal('36730.00'))

        # A pending proposed_update draft MUST exist with diff_summary
        update_draft = CourseSyncDraft.objects.get(
            university=self.murdoch,
            target_course=b1390,
            draft_type=CourseSyncDraft.TYPE_PROPOSED_UPDATE,
            status=CourseSyncDraft.STATUS_PENDING,
        )
        self.assertIn('38500', update_draft.diff_summary)

        # Missing course (H1257) MUST NOT be deleted; marked source_check_missing=True instead
        h1257 = Course.objects.get(university=self.murdoch, program_code='H1257')
        self.assertTrue(h1257.source_check_missing)
        self.assertTrue(h1257.is_approved)
        self.assertTrue(
            SourceCheckLog.objects.filter(
                university=self.murdoch,
                course=h1257,
                outcome=SourceCheckLog.OUTCOME_MISSING,
            ).exists()
        )

        # Approving the proposed update now updates B1390 tuition fee to 38,500
        self.staff_client.post(
            reverse('admin:core_coursesyncdraft_changelist'),
            data={
                'action': 'approve_selected_drafts',
                '_selected_action': [str(update_draft.pk)],
            },
        )
        b1390.refresh_from_db()
        self.assertEqual(b1390.tuition_fee, Decimal('38500.00'))

    def test_robots_txt_and_captcha_restrictions_are_respected_never_bypassed(self):
        disallowed_pages = {
            'https://www.murdoch.edu.au/robots.txt': FetchResult(
                url='https://www.murdoch.edu.au/robots.txt',
                status=200,
                body='User-agent: *\nDisallow: /\n',
            ),
        }
        run_robots = run_university_discovery_sync(
            university=self.murdoch,
            fetcher=self._make_mock_fetcher(disallowed_pages),
            max_pages=10,
            request_delay=0.0,
        )
        self.assertEqual(run_robots.status, SourceSyncRun.STATUS_BLOCKED)
        self.assertIn('Bulk CSV Import', run_robots.report_notes)
        self.assertEqual(Course.objects.filter(university=self.murdoch).count(), 0)

        captcha_pages = {
            'https://www.murdoch.edu.au/robots.txt': FetchResult(
                url='https://www.murdoch.edu.au/robots.txt',
                status=200,
                body='User-agent: *\nAllow: /\n',
            ),
            'https://www.murdoch.edu.au': FetchResult(
                url='https://www.murdoch.edu.au',
                status=403,
                body='<html><body>Please verify you are human (cf-challenge)</body></html>',
            ),
        }
        run_captcha = run_university_discovery_sync(
            university=self.murdoch,
            fetcher=self._make_mock_fetcher(captcha_pages),
            max_pages=10,
            request_delay=0.0,
        )
        self.assertEqual(run_captcha.status, SourceSyncRun.STATUS_BLOCKED)
        self.assertTrue(
            SourceCheckLog.objects.filter(
                sync_run=run_captcha,
                outcome=SourceCheckLog.OUTCOME_BLOCKED,
            ).exists()
        )

    def test_admin_discover_sync_button_requires_staff_and_runs_report(self):
        url = reverse('admin:core_university_discover_sync', args=[self.murdoch.pk])
        # Anonymous user blocked
        self.assertEqual(self.client.get(url).status_code, 302)

        # Staff user can open Discover & Sync page and trigger mocked run
        self.assertEqual(self.staff_client.get(url).status_code, 200)
        pages = self._sample_murdoch_pages()
        with patch('core.course_discovery.default_http_fetcher', side_effect=self._make_mock_fetcher(pages)):
            res = self.staff_client.post(
                url,
                data={
                    'course_catalogue_url': 'https://www.murdoch.edu.au/study/courses',
                    'max_pages': '25',
                },
            )
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Sync Report')
        self.assertContains(res, 'New drafts imported:')
        self.assertEqual(Course.objects.filter(university=self.murdoch, is_approved=False).count(), 3)


class Phase5FieldControlAndSecurityTests(TestCase):
    """Comprehensive tests for field-level sync precedence, SSRF, review dashboard, and rollback."""

    def setUp(self):
        User = get_user_model()
        self.regular_user = User.objects.create_user(username='plain_user', password='Password123!')
        self.staff_user = User.objects.create_superuser(
            username='chief_admin',
            email='chief@example.com',
            password='AdminPassword123!',
        )
        self.staff_client = Client()
        self.staff_client.force_login(self.staff_user)

        self.australia = Country.objects.get(name='Australia')
        self.murdoch = University.objects.create(
            country=self.australia,
            name='Murdoch University',
            official_website='https://www.murdoch.edu.au/',
            course_catalogue_url='https://www.murdoch.edu.au/study/courses',
            auto_sync_enabled=True,
            is_demo=False,
        )
        self.course = Course.objects.create(
            university=self.murdoch,
            name='Bachelor of Information Technology',
            program_code='B1390',
            degree_level=Course.DEGREE_BACHELORS,
            tuition_fee=Decimal('36730.00'),
            currency='AUD',
            tuition_academic_year='2026',
            tuition_fee_period='first year',
            duration='3 years full-time',
            min_ielts_overall=Decimal('6.0'),
            official_source_url='https://www.murdoch.edu.au/course/undergraduate/b1390',
            verification_date=date(2026, 12, 1),
            is_approved=True,
            is_active=True,
            is_demo=False,
        )

    def _mock_fetcher(self, pages):
        def _fetcher(url):
            clean = url.rstrip('/')
            return pages.get(url) or pages.get(clean) or FetchResult(url=url, status=404, error='Not Found')
        return _fetcher

    def _murdoch_update_pages(self, tuition='38,500', duration='4', ielts='6.5', indicative=False):
        indicative_text = '<p>Fees are indicative only.</p>' if indicative else ''
        return {
            'https://www.murdoch.edu.au/robots.txt': FetchResult(
                url='https://www.murdoch.edu.au/robots.txt',
                status=200,
                body='User-agent: *\nAllow: /\n',
            ),
            'https://www.murdoch.edu.au/study/courses': FetchResult(
                url='https://www.murdoch.edu.au/study/courses',
                status=200,
                body='<html><body><a href="/course/undergraduate/b1390">BIT</a></body></html>',
            ),
            'https://www.murdoch.edu.au/course/undergraduate/b1390': FetchResult(
                url='https://www.murdoch.edu.au/course/undergraduate/b1390',
                status=200,
                body=(
                    '<html><head><title>Bachelor of Information Technology</title></head><body>'
                    '<h1>Bachelor of Information Technology</h1>'
                    '<script>function getTitle(){return "Bachelor of Information Technology";}'
                    'function getCourseCode(){return "B1390";}</script>'
                    f'<p>Full time duration: {duration}</p>'
                    f'<p>First year fee (international): 2027 ${tuition}</p>'
                    f'{indicative_text}'
                    f'<p>IELTS overall {ielts}.</p>'
                    '</body></html>'
                ),
            ),
        }

    def test_policy_precedence_field_gt_course_gt_university_gt_global(self):
        settings_obj = SyncSettings.get_solo()
        settings_obj.default_update_policy = POLICY_REQUIRE_APPROVAL
        settings_obj.save()

        # Global default
        self.assertEqual(resolve_field_policy(self.course, 'duration')[0], POLICY_REQUIRE_APPROVAL)

        # Global field rule overrides global default
        FieldSyncPolicy.objects.create(field_name='duration', policy=POLICY_AUTO_UPDATE)
        self.assertEqual(resolve_field_policy(self.course, 'duration')[0], POLICY_AUTO_UPDATE)

        # University default overrides global field rule
        self.murdoch.sync_update_policy = POLICY_LOCKED
        self.murdoch.save()
        self.assertEqual(resolve_field_policy(self.course, 'duration')[0], POLICY_LOCKED)

        # University field rule overrides university default
        FieldSyncPolicy.objects.create(
            university=self.murdoch,
            field_name='duration',
            policy=POLICY_REQUIRE_APPROVAL,
        )
        self.assertEqual(resolve_field_policy(self.course, 'duration')[0], POLICY_REQUIRE_APPROVAL)

        # Course default overrides university field rule
        self.course.sync_update_policy = POLICY_AUTO_UPDATE
        self.course.save()
        self.assertEqual(resolve_field_policy(self.course, 'duration')[0], POLICY_AUTO_UPDATE)

        # Course field rule overrides everything else
        FieldSyncPolicy.objects.create(
            university=self.murdoch,
            course=self.course,
            field_name='duration',
            policy=POLICY_LOCKED,
        )
        self.assertEqual(resolve_field_policy(self.course, 'duration')[0], POLICY_LOCKED)

    def test_auto_update_require_approval_and_locked_fields_during_sync(self):
        settings_obj = SyncSettings.get_solo()
        settings_obj.default_update_policy = POLICY_REQUIRE_APPROVAL
        settings_obj.save()

        # duration = AUTO_UPDATE (high confidence), tuition_fee = REQUIRE_APPROVAL, min_ielts_overall = LOCKED
        FieldSyncPolicy.objects.create(
            university=self.murdoch,
            course=self.course,
            field_name='duration',
            policy=POLICY_AUTO_UPDATE,
        )
        FieldSyncPolicy.objects.create(
            university=self.murdoch,
            course=self.course,
            field_name='min_ielts_overall',
            policy=POLICY_LOCKED,
        )

        run = run_university_discovery_sync(
            university=self.murdoch,
            fetcher=self._mock_fetcher(self._murdoch_update_pages(tuition='38,500', duration='4', ielts='7.0')),
            max_pages=10,
            request_delay=0.0,
        )

        self.course.refresh_from_db()
        # AUTO_UPDATE applied duration automatically
        self.assertEqual(self.course.duration, '4 years full-time')
        self.assertGreaterEqual(run.auto_applied_count, 1)
        self.assertTrue(
            CourseChangeHistory.objects.filter(
                course=self.course,
                field_name='duration',
                change_source=CourseChangeHistory.SOURCE_AUTO_UPDATE,
            ).exists()
        )
        self.assertTrue(
            ApprovedCourseChange.objects.filter(
                course=self.course,
                field_name='duration',
                applied_automatically=True,
            ).exists()
        )

        # REQUIRE_APPROVAL kept old tuition_fee and created PendingCourseChange
        self.assertEqual(self.course.tuition_fee, Decimal('36730.00'))
        pending_fee = PendingCourseChange.objects.get(
            course=self.course,
            field_name='tuition_fee',
            status=CourseFieldChange.STATUS_PENDING,
        )
        self.assertEqual(pending_fee.old_value, '36730.00')
        self.assertEqual(pending_fee.proposed_value, '38500.00')

        # LOCKED kept min_ielts_overall untouched and created NO pending overwrite
        self.assertEqual(self.course.min_ielts_overall, Decimal('6.0'))
        self.assertFalse(
            CourseFieldChange.objects.filter(course=self.course, field_name='min_ielts_overall').exists()
        )

        # Re-running same sync detects duplicate pending change without creating another pending row
        run_university_discovery_sync(
            university=self.murdoch,
            fetcher=self._mock_fetcher(self._murdoch_update_pages(tuition='38,500', duration='4', ielts='7.0')),
            max_pages=10,
            request_delay=0.0,
        )
        self.assertEqual(
            PendingCourseChange.objects.filter(
                course=self.course,
                field_name='tuition_fee',
                status=CourseFieldChange.STATUS_PENDING,
            ).count(),
            1,
        )

    def test_low_confidence_auto_update_falls_back_to_require_approval(self):
        FieldSyncPolicy.objects.create(
            university=self.murdoch,
            course=self.course,
            field_name='tuition_fee',
            policy=POLICY_AUTO_UPDATE,
        )

        # Page says "indicative only" -> tuition_fee confidence drops to 0.70 (< 0.85)
        run_university_discovery_sync(
            university=self.murdoch,
            fetcher=self._mock_fetcher(self._murdoch_update_pages(tuition='39,000', duration='3', ielts='6.0', indicative=True)),
            max_pages=10,
            request_delay=0.0,
        )

        self.course.refresh_from_db()
        self.assertEqual(self.course.tuition_fee, Decimal('36730.00'))
        pending = PendingCourseChange.objects.get(
            course=self.course,
            field_name='tuition_fee',
            status=CourseFieldChange.STATUS_PENDING,
        )
        self.assertIn('Low extraction confidence', pending.reason)

    def test_manual_edit_records_history_and_never_unlocks_locked_field(self):
        lock_policy = FieldSyncPolicy.objects.create(
            university=self.murdoch,
            course=self.course,
            field_name='min_ielts_overall',
            policy=POLICY_LOCKED,
        )

        # Authorized admin deliberately edits the locked field in Django Admin
        res = self.staff_client.post(
            reverse('admin:core_course_change', args=[self.course.pk]),
            data={
                'university': self.murdoch.pk,
                'name': self.course.name,
                'program_code': 'B1390',
                'degree_level': Course.DEGREE_BACHELORS,
                'tuition_fee': '36730.00',
                'currency': 'AUD',
                'tuition_academic_year': '2026',
                'tuition_fee_period': 'first year',
                'duration': '3 years full-time',
                'campus': '',
                'intake': '',
                'min_ielts_overall': '6.5',
                'min_ielts_listening': '',
                'min_ielts_reading': '',
                'min_ielts_writing': '',
                'min_ielts_speaking': '',
                'min_gpa_cgpa': '',
                'grading_scale': '',
                'academic_background_requirements': '',
                'scholarship_details': '',
                'official_source_url': self.course.official_source_url,
                'verification_date': '2026-12-08',
                'sync_update_policy': '',
                'is_approved': 'on',
                'is_active': 'on',
                'field_sync_policies-TOTAL_FORMS': '0',
                'field_sync_policies-INITIAL_FORMS': '0',
                'field_sync_policies-MIN_NUM_FORMS': '0',
                'field_sync_policies-MAX_NUM_FORMS': '1000',
            },
        )
        self.assertEqual(res.status_code, 302)
        self.course.refresh_from_db()
        self.assertEqual(self.course.min_ielts_overall, Decimal('6.5'))

        # Manual edit MUST record CourseChangeHistory and NEVER silently unlock the field!
        lock_policy.refresh_from_db()
        self.assertEqual(lock_policy.policy, POLICY_LOCKED)
        self.assertTrue(
            CourseChangeHistory.objects.filter(
                course=self.course,
                field_name='min_ielts_overall',
                change_source=CourseChangeHistory.SOURCE_MANUAL_ADMIN,
                old_value='6.0',
                new_value='6.5',
            ).exists()
        )

    def test_csv_update_records_history_and_preserves_locked_policies(self):
        lock_policy = FieldSyncPolicy.objects.create(
            university=self.murdoch,
            course=self.course,
            field_name='tuition_fee',
            policy=POLICY_LOCKED,
        )
        csv_text = (
            'course_name,program_code,degree_level,tuition_fee,currency,intake\n'
            "Bachelor of Information Technology,B1390,Bachelor's,37900,AUD,February / July\n"
        )
        preview = validate_csv_import(csv_text, self.murdoch, import_mode='update_existing')
        self.assertTrue(any('Skipped LOCKED field(s)' in w for w in preview['rows'][0]['warnings']))

        execute_csv_import(
            csv_text,
            self.murdoch,
            import_mode='update_existing',
            actor=self.staff_user,
        )
        self.course.refresh_from_db()
        # LOCKED tuition_fee MUST NOT be overwritten by CSV import
        self.assertEqual(self.course.tuition_fee, Decimal('36730.00'))
        # Unlocked intake field updates cleanly and logs history
        self.assertEqual(self.course.intake, 'February / July')
        lock_policy.refresh_from_db()
        self.assertEqual(lock_policy.policy, POLICY_LOCKED)
        self.assertTrue(
            CourseChangeHistory.objects.filter(
                course=self.course,
                field_name='intake',
                change_source=CourseChangeHistory.SOURCE_CSV_IMPORT,
            ).exists()
        )

    def test_admin_review_approve_reject_and_rollback(self):
        run_university_discovery_sync(
            university=self.murdoch,
            fetcher=self._mock_fetcher(self._murdoch_update_pages(tuition='38,500', duration='4', ielts='6.5')),
            max_pages=10,
            request_delay=0.0,
        )
        pending_fee = PendingCourseChange.objects.get(course=self.course, field_name='tuition_fee')
        pending_dur = PendingCourseChange.objects.get(course=self.course, field_name='duration')

        # Approve tuition fee individually via review view
        review_url = reverse('admin:core_pendingcoursechange_review', args=[pending_fee.pk])
        self.assertEqual(self.staff_client.post(review_url, data={'decision': 'approve'}).status_code, 302)
        self.course.refresh_from_db()
        self.assertEqual(self.course.tuition_fee, Decimal('38500.00'))
        self.assertTrue(ApprovedCourseChange.objects.filter(pk=pending_fee.pk).exists())

        # Reject duration individually via review view
        reject_url = reverse('admin:core_pendingcoursechange_review', args=[pending_dur.pk])
        self.assertEqual(self.staff_client.post(reject_url, data={'decision': 'reject'}).status_code, 302)
        self.course.refresh_from_db()
        self.assertEqual(self.course.duration, '3 years full-time')
        self.assertTrue(RejectedCourseChange.objects.filter(pk=pending_dur.pk).exists())

        # Rollback the approved tuition fee change via CourseChangeHistoryAdmin action
        hist = CourseChangeHistory.objects.get(
            course=self.course,
            field_name='tuition_fee',
            change_source=CourseChangeHistory.SOURCE_APPROVAL,
        )
        rollback_res = self.staff_client.post(
            reverse('admin:core_coursechangehistory_changelist'),
            data={
                'action': 'rollback_selected_changes',
                '_selected_action': [str(hist.pk)],
            },
        )
        self.assertEqual(rollback_res.status_code, 302)
        self.course.refresh_from_db()
        self.assertEqual(self.course.tuition_fee, Decimal('36730.00'))
        hist.refresh_from_db()
        self.assertTrue(hist.is_rolled_back)
        self.assertTrue(
            CourseChangeHistory.objects.filter(
                course=self.course,
                field_name='tuition_fee',
                change_source=CourseChangeHistory.SOURCE_ROLLBACK,
                new_value='36730.00',
            ).exists()
        )

    def test_failed_extraction_and_missing_course_ambiguity_logs(self):
        pages_404 = {
            'https://www.murdoch.edu.au/robots.txt': FetchResult(
                url='https://www.murdoch.edu.au/robots.txt',
                status=200,
                body='User-agent: *\nAllow: /\n',
            ),
            'https://www.murdoch.edu.au/study/courses': FetchResult(
                url='https://www.murdoch.edu.au/study/courses',
                status=500,
                error='Internal Server Error',
            ),
            'https://www.murdoch.edu.au/course/undergraduate/b1390': FetchResult(
                url='https://www.murdoch.edu.au/course/undergraduate/b1390',
                status=404,
                error='Not Found',
            ),
        }
        run = run_university_discovery_sync(
            university=self.murdoch,
            fetcher=self._mock_fetcher(pages_404),
            max_pages=10,
            request_delay=0.0,
        )
        self.assertEqual(run.missing_count, 1)
        self.assertEqual(run.failed_count, 1)
        self.course.refresh_from_db()
        self.assertTrue(self.course.source_check_missing)
        self.assertTrue(self.course.is_approved)  # Preserved, never deleted
        self.assertEqual(FailedWebsiteCheck.objects.filter(sync_run=run).count(), 2)

    def test_ssrf_url_validation_and_redirect_blocking(self):
        unsafe_urls = [
            'http://www.murdoch.edu.au/study/courses',
            'file:///etc/passwd',
            'https://127.0.0.1/admin',
            'https://localhost/internal',
            'https://169.254.169.254/latest/meta-data/',
            'https://10.0.0.5/secret',
            'https://192.168.1.10/',
            'https://user:pass@www.murdoch.edu.au/',
        ]
        for bad_url in unsafe_urls:
            with self.assertRaises(ValidationError, msg=f'Expected SSRF block for {bad_url}'):
                validate_public_https_url(bad_url, resolve_dns=False)

        with self.assertRaises(ValidationError):
            validate_public_https_url(
                'https://evil-domain.example.com/phish',
                allowed_domain_url='https://www.murdoch.edu.au/',
                resolve_dns=False,
            )

        # Valid public HTTPS URL on official domain passes
        self.assertEqual(
            validate_public_https_url(
                'https://www.murdoch.edu.au/study/courses/',
                allowed_domain_url='https://www.murdoch.edu.au/',
                resolve_dns=False,
            ),
            'https://www.murdoch.edu.au/study/courses',
        )

        # Redirect to localhost/off-domain is blocked by default_http_fetcher
        blocked_res = default_http_fetcher(
            'http://127.0.0.1:8000/',
            allowed_domain_url='https://www.murdoch.edu.au/',
        )
        self.assertIn('SSRF blocked', blocked_res.error)

    def test_admin_dashboard_views_and_student_filtering_remain_functional(self):
        # All Admin Change Review Dashboard views load cleanly for authorized staff
        for url_name in (
            'admin:core_syncsettings_changelist',
            'admin:core_fieldsyncpolicy_changelist',
            'admin:core_lockedfieldpolicy_changelist',
            'admin:core_pendingcoursechange_changelist',
            'admin:core_approvedcoursechange_changelist',
            'admin:core_rejectedcoursechange_changelist',
            'admin:core_failedwebsitecheck_changelist',
            'admin:core_coursechangehistory_changelist',
        ):
            self.assertEqual(self.staff_client.get(reverse(url_name)).status_code, 200, url_name)

        # Non-staff user is blocked from sensitive Admin dashboard views
        non_staff = Client()
        non_staff.force_login(self.regular_user)
        self.assertEqual(non_staff.get(reverse('admin:core_syncsettings_changelist')).status_code, 302)
        self.assertEqual(non_staff.get(reverse('admin:core_coursechangehistory_changelist')).status_code, 302)

        # Student profile filtering & catalog separation remain intact
        StudentProfile.objects.create(
            first_name='Sara',
            last_name='Khan',
            mobile='+8801711000001',
            email='sara-private@example.com',
            ssc_gpa=Decimal('4.90'),
            ssc_passing_year=2020,
            hsc_gpa=Decimal('4.80'),
            hsc_passing_year=2022,
            ielts_overall=Decimal('6.5'),
        )
        catalog_res = self.client.get(reverse('core:catalog'))
        self.assertEqual(catalog_res.status_code, 200)
        self.assertNotContains(catalog_res, 'sara-private@example.com')
        murdoch_entry = next(u for u in catalog_res.json()['universities'] if u['id'] == self.murdoch.slug)
        self.assertEqual(len(murdoch_entry['courses']), 1)
        self.assertEqual(murdoch_entry['courses'][0]['degree_level'], Course.DEGREE_BACHELORS)
        self.assertEqual(murdoch_entry['courses'][0]['tuition_fee_period'], 'first year')


class Phase6SmartRecommendationsAndSyncTests(TestCase):
    """Covers TEST 1 through TEST 10 for optional IELTS/PTE, 6 countries, detailed courses, and sync resilience."""

    def setUp(self):
        from .models import EligibilityResult, Scholarship

        self.EligibilityResult = EligibilityResult
        self.Scholarship = Scholarship

        self.australia = Country.objects.get(name='Australia')
        self.uk = Country.objects.get(name='United Kingdom')

        self.uni_au = University.objects.create(
            country=self.australia,
            name='Deakin University',
            slug='deakin-university',
            campus_location='Burwood, Melbourne, Victoria',
            city='Melbourne',
            state_province='Victoria',
            logo_url='https://www.deakin.edu.au/logo.png',
            official_website='https://www.deakin.edu.au',
            admission_website='https://www.deakin.edu.au/study/how-to-apply',
            qs_ranking=197,
            qs_ranking_year=2026,
            qs_source_url='https://www.topuniversities.com/universities/deakin-university',
            last_verified_date=date(2026, 12, 10),
            is_demo=False,
        )
        self.bachelor_course = Course.objects.create(
            university=self.uni_au,
            name='Bachelor of Computer Science',
            program_code='S306',
            degree_level=Course.DEGREE_BACHELORS,
            teaching_language=Course.TEACHING_LANG_ENGLISH,
            faculty_department='Faculty of Science, Engineering and Built Environment',
            course_overview='Undergraduate computing and software design degree.',
            study_mode='Full-time, On-campus',
            tuition_fee=Decimal('41200.00'),
            currency='AUD',
            tuition_academic_year='2026',
            tuition_fee_period='per year',
            total_program_fee=Decimal('123600.00'),
            additional_mandatory_fees='OSHC health cover required',
            tuition_source_url='https://www.deakin.edu.au/courses/fees',
            duration='3 years full-time',
            campus='Melbourne Burwood Campus',
            intake='March / July',
            application_opening_date='2026-01-10',
            application_deadline='2026-02-15',
            min_ssc_gpa=Decimal('4.00'),
            min_hsc_gpa=Decimal('4.20'),
            min_ielts_overall=Decimal('6.5'),
            ielts_test_type='IELTS Academic',
            min_pte_overall=58,
            moi_policy=Course.MOI_CONDITIONAL,
            moi_notes='Subject to degree faculty approval',
            moi_source_url='https://www.deakin.edu.au/english-requirements',
            academic_background_requirements='HSC Higher Secondary',
            subject_prerequisites='',
            official_source_url='https://www.deakin.edu.au/course/bachelor-computer-science',
            entry_requirements_source_url='https://www.deakin.edu.au/course/bachelor-computer-science#entry',
            english_requirements_source_url='https://www.deakin.edu.au/english-requirements',
            scholarship_source_url='https://www.deakin.edu.au/scholarships',
            application_portal_url='https://www.deakin.edu.au/apply',
            verification_date=date(2026, 12, 10),
            is_verified=True,
            is_demo=False,
        )
        self.bachelor_bands_course = Course.objects.create(
            university=self.uni_au,
            name='Bachelor of Nursing',
            program_code='H326',
            degree_level=Course.DEGREE_BACHELORS,
            teaching_language=Course.TEACHING_LANG_ENGLISH,
            min_hsc_gpa=Decimal('4.00'),
            min_ielts_overall=Decimal('7.0'),
            min_ielts_listening=Decimal('7.0'),
            min_ielts_reading=Decimal('7.0'),
            min_ielts_writing=Decimal('7.0'),
            min_ielts_speaking=Decimal('7.0'),
            official_source_url='https://www.deakin.edu.au/course/bachelor-nursing',
            verification_date=date(2026, 12, 10),
            is_verified=True,
            is_demo=False,
        )
        self.unverified_course = Course.objects.create(
            university=self.uni_au,
            name='Bachelor of Arts',
            program_code='A300',
            degree_level=Course.DEGREE_BACHELORS,
            is_demo=False,
        )
        self.masters_course = Course.objects.create(
            university=self.uni_au,
            name='Master of Information Technology',
            program_code='S779',
            degree_level=Course.DEGREE_MASTERS,
            min_bachelor_cgpa=Decimal('3.00'),
            min_ielts_overall=Decimal('6.5'),
            min_pte_overall=58,
            official_source_url='https://www.deakin.edu.au/course/master-it',
            is_verified=True,
            is_demo=False,
        )
        self.scholarship = self.Scholarship.objects.create(
            university=self.uni_au,
            course=self.bachelor_course,
            name='Deakin International Scholarship',
            amount_or_percentage='25% tuition fee reduction',
            eligibility_criteria='Minimum HSC GPA 4.50',
            min_gpa_cgpa=Decimal('4.50'),
            grading_scale='out of 5.00',
            deadline='2026-02-01',
            benefits='25% off annual tuition fee',
            official_website='https://www.deakin.edu.au/scholarships/international',
            verification_date=date(2026, 12, 10),
        )

    def test_1_profile_without_ielts_or_pte_saves_and_marks_potentially_eligible(self):
        res = self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(ielts_overall='', pte_overall=''),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body['ok'])
        self.assertEqual(body['profile']['ielts_overall'], '')
        self.assertEqual(body['profile']['pte_overall'], '')
        self.assertFalse(body['profile']['has_english_test'])

        deakin = next(u for u in body['catalog']['universities'] if u['id'] == 'deakin-university')
        bachelor = next(c for c in deakin['courses'] if c['id'] == self.bachelor_course.pk)
        ev = bachelor['eligibility']
        self.assertEqual(ev['overall_status'], 'profile_incomplete')
        self.assertIn(
            'English language proficiency requirements need to be confirmed.',
            ' '.join(ev['reasons']),
        )
        self.assertEqual(ev['disclaimer'], 'Final admission decisions are made by the respective university.')

        # Insufficient Information when course lacks verified academic & English criteria
        unverified = next(c for c in deakin['courses'] if c['id'] == self.unverified_course.pk)
        self.assertEqual(unverified['eligibility']['overall_status'], 'insufficient_information')

        # If academic GPA fails, course is excluded from default catalog results (while direct eval shows improvement_required)
        low_res = self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(hsc_gpa='3.50', ielts_overall='', pte_overall=''),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        deakin_low = next(u for u in low_res.json()['catalog']['universities'] if u['id'] == 'deakin-university')
        self.assertFalse(any(c['id'] == self.bachelor_course.pk for c in deakin_low['courses']))
        det_low = self.client.get(reverse('core:course_detail_api', kwargs={'course_id': self.bachelor_course.pk})).json()
        self.assertIn(det_low['course']['eligibility']['overall_status'], ('not_eligible', 'improvement_required'))

    def test_2_ielts_only_and_individual_band_handling(self):
        res = self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(ielts_overall='7.0', pte_overall=''),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res.status_code, 200)
        deakin = next(u for u in res.json()['catalog']['universities'] if u['id'] == 'deakin-university')
        bachelor = next(c for c in deakin['courses'] if c['id'] == self.bachelor_course.pk)
        self.assertEqual(bachelor['eligibility']['overall_status'], 'eligible')

        # Course with individual band requirements cannot claim confirmed Eligible when profile lacks band scores
        nursing = next(c for c in deakin['courses'] if c['id'] == self.bachelor_bands_course.pk)
        self.assertEqual(nursing['eligibility']['overall_status'], 'profile_incomplete')

        fail_res = self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(ielts_overall='5.5', pte_overall=''),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        deakin_fail = next(u for u in fail_res.json()['catalog']['universities'] if u['id'] == 'deakin-university')
        self.assertFalse(any(c['id'] == self.bachelor_course.pk for c in deakin_fail['courses']))
        det_fail = self.client.get(reverse('core:course_detail_api', kwargs={'course_id': self.bachelor_course.pk})).json()
        self.assertIn(det_fail['course']['eligibility']['overall_status'], ('not_eligible', 'improvement_required'))

    def test_3_pte_only_profile_evaluates_pte_eligibility(self):
        res = self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(ielts_overall='', pte_overall='60'),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res.status_code, 200)
        deakin = next(u for u in res.json()['catalog']['universities'] if u['id'] == 'deakin-university')
        bachelor = next(c for c in deakin['courses'] if c['id'] == self.bachelor_course.pk)
        self.assertEqual(bachelor['eligibility']['overall_status'], 'eligible')
        self.assertTrue(any('PTE Academic score 60 meets' in r for r in bachelor['eligibility']['reasons']))

    def test_4_both_ielts_and_pte_profile_evaluates_both_scores_and_persists_results(self):
        res = self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(ielts_overall='6.5', pte_overall='62'),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res.status_code, 200)
        deakin = next(u for u in res.json()['catalog']['universities'] if u['id'] == 'deakin-university')
        bachelor = next(c for c in deakin['courses'] if c['id'] == self.bachelor_course.pk)
        reasons_joined = ' '.join(bachelor['eligibility']['reasons'])
        self.assertIn('IELTS score 6.5 meets', reasons_joined)
        self.assertIn('PTE Academic score 62 meets', reasons_joined)
        self.assertTrue(self.EligibilityResult.objects.filter(course=self.bachelor_course).exists())

    def test_5_6_7_8_9_strict_degree_filtering_six_countries_and_course_details(self):
        # HSC-only student: backend MUST return ONLY Bachelor's courses (no Master's)
        self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(ielts_overall='6.5', pte_overall=''),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        rec_bachelors = self.client.get(reverse('core:recommendations')).json()
        deakin_b = next(u for u in rec_bachelors['universities'] if u['id'] == 'deakin-university')
        self.assertTrue(deakin_b['courses'])
        self.assertEqual({c['degree_level'] for c in deakin_b['courses']}, {Course.DEGREE_BACHELORS})
        # Bachelor of Nursing requires IELTS 7.0 (> 6.5), so strict filtering excludes it cleanly
        self.assertEqual(len(deakin_b['courses']), 2)
        self.assertNotIn(self.bachelor_bands_course.pk, {c['id'] for c in deakin_b['courses']})

        # Six countries present
        country_names = [c['id'] for c in rec_bachelors['countries']]
        self.assertEqual(
            country_names,
            ['Australia', 'United Kingdom', 'Canada', 'New Zealand', 'Malaysia', 'South Korea'],
        )
        for country_name in country_names:
            self.assertTrue(any(u['country'] == country_name for u in rec_bachelors['universities']))

        # Detailed course payload verification
        bachelor = next(c for c in deakin_b['courses'] if c['id'] == self.bachelor_course.pk)
        self.assertEqual(bachelor['total_program_fee'], '123,600.00')
        self.assertEqual(bachelor['ielts_test_type'], 'IELTS Academic')
        self.assertEqual(bachelor['min_pte_overall'], '58')
        self.assertEqual(bachelor['moi_policy'], Course.MOI_CONDITIONAL)
        self.assertEqual(bachelor['moi_policy_label'], 'MOI Conditionally Accepted')
        self.assertEqual(bachelor['moi_source_url'], 'https://www.deakin.edu.au/english-requirements')
        self.assertEqual(bachelor['scholarships'][0]['name'], 'Deakin International Scholarship')
        self.assertIn('Scholarship check:', bachelor['eligibility']['scholarship_status'])

        # Update to Bachelor-qualified profile: backend MUST return ONLY Master's courses (no Bachelor's)
        self.client.post(
            reverse('core:save_profile'),
            data=valid_payload(bachelor_cgpa='3.40', bachelor_passing_year='2025', ielts_overall='6.5'),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        rec_masters = self.client.get(reverse('core:recommendations')).json()
        deakin_m = next(u for u in rec_masters['universities'] if u['id'] == 'deakin-university')
        self.assertEqual({c['degree_level'] for c in deakin_m['courses']}, {Course.DEGREE_MASTERS})
        self.assertEqual(deakin_m['courses'][0]['id'], self.masters_course.pk)

    def test_10_sync_qs_rankings_and_country_coverage_reconciliation(self):
        from .models import CountryDiscoveryCoverage
        from .qs_rankings import sync_qs_rankings
        from .source_adapters import discover_universities_from_official_feed

        feed_json = (
            '{"authoritative_total": 42, "source_name": "Study Australia Directory", '
            '"universities": ['
            '{"name": "Deakin University", "city": "Melbourne", "qs_ranking": 195, "qs_ranking_year": 2026, '
            '"official_website": "https://www.deakin.edu.au"}, '
            '{"name": "Charles Sturt University", "city": "Bathurst", "official_website": "https://www.csu.edu.au"}'
            ']}'
        )
        summary = discover_universities_from_official_feed(
            self.australia,
            'https://www.studyaustralia.gov.au/institutions.json',
            fetcher=lambda u: FetchResult(url=u, status=200, body=feed_json, content_type='application/json'),
        )
        self.assertEqual(summary['created'], 1)
        self.assertEqual(summary['updated'], 1)
        # Unranked university must NOT be excluded
        csu = University.objects.get(country=self.australia, name='Charles Sturt University')
        self.assertIsNone(csu.qs_ranking)
        self.assertEqual(csu.official_domain, 'csu.edu.au')

        cov = CountryDiscoveryCoverage.objects.get(country=self.australia)
        self.assertEqual(cov.authoritative_institution_count, 42)
        self.assertGreaterEqual(cov.unranked_university_count, 1)

        # QS ranking update from structured official feed & blocked preservation
        qs_json = '{"edition": 2027, "rankings": [{"name": "Deakin University", "qs_ranking": 188, "qs_ranking_year": 2027}]}'
        qs_res = sync_qs_rankings(
            fetcher=lambda u: FetchResult(
                url=u,
                status=200,
                body='User-agent: *\nAllow: /' if u.endswith('/robots.txt') else qs_json,
                content_type='application/json' if not u.endswith('/robots.txt') else 'text/plain',
            )
        )
        self.assertEqual(qs_res['status'], 'success')
        self.uni_au.refresh_from_db()
        self.assertEqual(self.uni_au.qs_ranking, 188)
        self.assertEqual(self.uni_au.qs_ranking_year, 2027)

        blocked_qs = sync_qs_rankings(
            fetcher=lambda u: FetchResult(url=u, status=403, error='Forbidden')
        )
        self.assertEqual(blocked_qs['status'], 'blocked')
        self.uni_au.refresh_from_db()
        self.assertEqual(self.uni_au.qs_ranking, 188)  # Preserved!

        # Course sync detects PTE and MOI updates via AUTO_UPDATE when policy permits
        self.uni_au.sync_update_policy = POLICY_AUTO_UPDATE
        self.uni_au.course_catalogue_url = 'https://www.deakin.edu.au/courses'
        self.uni_au.save(update_fields=['sync_update_policy', 'course_catalogue_url'])

        updated_pages = {
            'https://www.deakin.edu.au/robots.txt': FetchResult(
                url='https://www.deakin.edu.au/robots.txt', status=200, body='User-agent: *\nAllow: /'
            ),
            'https://www.deakin.edu.au/courses': FetchResult(
                url='https://www.deakin.edu.au/courses',
                status=200,
                body='<html><body><h1>Courses</h1><a href="/course/bachelor-computer-science">Bachelor of Computer Science</a></body></html>',
            ),
            'https://www.deakin.edu.au/course/bachelor-computer-science': FetchResult(
                url='https://www.deakin.edu.au/course/bachelor-computer-science',
                status=200,
                body=(
                    '<html><body><h1>Bachelor of Computer Science</h1>'
                    '<p>Program code: S306</p>'
                    '<p>PTE Academic overall score of 61</p>'
                    '<p>MOI accepted for eligible applicants.</p>'
                    '</body></html>'
                ),
            ),
        }
        run = run_university_discovery_sync(
            self.uni_au,
            fetcher=lambda u: updated_pages.get(u, FetchResult(url=u, status=404)),
            request_delay=0,
            max_pages=10,
        )
        self.assertEqual(run.status, SourceSyncRun.STATUS_SUCCESS)
        self.bachelor_course.refresh_from_db()
        self.assertEqual(self.bachelor_course.min_pte_overall, 61)
        self.assertEqual(self.bachelor_course.moi_policy, Course.MOI_ACCEPTED)

    def test_11_unavailable_source_retries_logs_error_and_preserves_verified_data(self):
        attempts = {'count': 0}

        def flaky_fetcher(url):
            if url.endswith('/robots.txt'):
                return FetchResult(url=url, status=200, body='User-agent: *\nAllow: /')
            attempts['count'] += 1
            return FetchResult(url=url, status=503, error='Service Unavailable')

        self.uni_au.course_catalogue_url = 'https://www.deakin.edu.au/courses'
        self.uni_au.save(update_fields=['course_catalogue_url'])

        run = run_university_discovery_sync(
            self.uni_au,
            fetcher=flaky_fetcher,
            request_delay=0,
            max_pages=5,
        )
        self.assertGreaterEqual(attempts['count'], 3)
        self.assertEqual(run.status, SourceSyncRun.STATUS_PARTIAL)
        self.assertGreaterEqual(run.failed_count, 1)
        self.assertTrue(
            FailedWebsiteCheck.objects.filter(university=self.uni_au, outcome=SourceCheckLog.OUTCOME_FAILED).exists()
        )
        self.bachelor_course.refresh_from_db()
        self.assertEqual(self.bachelor_course.tuition_fee, Decimal('41200.00'))
        self.assertEqual(self.bachelor_course.min_pte_overall, 58)


class Phase7AutomatedDiscoveryAndPaginationTests(TestCase):
    """Tests for 6-country official discovery, canonical dedup, data collector, and paginated matching APIs."""

    def setUp(self):
        self.client = Client()
        self.au = Country.objects.get(name='Australia')
        self.uk = Country.objects.get(name='United Kingdom')
        self.nz = Country.objects.get(name='New Zealand')
        self.ca = Country.objects.get(name='Canada')
        self.my = Country.objects.get(name='Malaysia')
        self.kr = Country.objects.get(name='South Korea')

    def test_01_official_adapters_all_six_countries_and_canonical_dedup(self):
        au_html = (
            '<a href="https://study.unsw.edu.au">University of New South Wales\'s website</a>'
            '<a href="https://www.monash.edu/study/international">Monash University\'s website</a>'
            '<a href="https://unimelb.edu.au/">University of Melbourne\'s website</a>'
        )
        uk_json = (
            '{"details":{"attachments":[{"url":"https://assets.publishing.service.gov.uk/sponsors.csv"}]}}'
        )
        uk_csv = (
            'Sponsor Name,Town/City,Sponsor Type,Route,Status\n'
            'University of Leeds,Leeds,Higher Education Institution (HEI),Student,Student Track Record\n'
            'The University of Manchester,Manchester,Higher Education Institution (HEI),Student,Student Track Record\n'
            'Random Training Limited,London,Higher Education Institution (HEI),Student,Student\n'
        )
        nz_html = (
            '<a href="https://www.wgtn.ac.nz">Victoria University of Wellington</a>'
            '<a href="https://www.auckland.ac.nz">Waipapa Taumata Rau, University of Auckland</a>'
        )
        ca_html = (
            '<script>var coordinates = ['
            '{"lat":43.66,"lng":-79.39,"data":{"drive":false,"zip":"M5S","city":"Toronto",'
            '"name":"<a href=\\\'/849/search.canada?id=101\\\'>University of Toronto"}}'
            ',{"lat":45.50,"lng":-73.57,"data":{"drive":false,"zip":"H3A","city":"Montreal",'
            '"name":"<a href=\\\'/849/search.canada?id=102\\\'>McGill University"}}'
            ',{"lat":49.26,"lng":-123.24,"data":{"drive":false,"zip":"V6T","city":"Vancouver",'
            '"name":"<a href=\\\'/849/search.canada?id=103\\\'>University of British Columbia (Okanagan)"}}'
            '];</script>'
        )
        my_pub = '<a href="eiptaKPList.cfm?id=1">Universiti Teknologi Malaysia (UTM)</a>'
        my_priv = '<a href="eakrKPList.cfm?id=2">Taylor\'s University</a>'
        kr_html = '<dl><dt>Universities (2)</dt><dd><p>KAIST, SEOUL NATIONAL UNIVERSITY (SNU)</p></dd></dl>'

        pages = {
            UniversityDiscoveryService.COUNTRY_SOURCE_SPECS['Australia']['source_url']: au_html,
            UniversityDiscoveryService.COUNTRY_SOURCE_SPECS['United Kingdom']['source_url']: uk_json,
            'https://assets.publishing.service.gov.uk/sponsors.csv': uk_csv,
            UniversityDiscoveryService.COUNTRY_SOURCE_SPECS['New Zealand']['source_url']: nz_html,
            UniversityDiscoveryService.COUNTRY_SOURCE_SPECS['Canada']['source_url']: ca_html,
            UniversityDiscoveryService.COUNTRY_SOURCE_SPECS['Malaysia']['source_url']: my_pub,
            UniversityDiscoveryService.COUNTRY_SOURCE_SPECS['Malaysia']['secondary_url']: my_priv,
            UniversityDiscoveryService.COUNTRY_SOURCE_SPECS['South Korea']['source_url']: kr_html,
        }

        def mocked_fetcher(url):
            if url.endswith('/robots.txt'):
                return FetchResult(url=url, status=200, body='User-agent: *\nAllow: /')
            body = pages.get(url)
            if body is None:
                return FetchResult(url=url, status=404, error='Not found')
            return FetchResult(url=url, status=200, body=body)

        svc = UniversityDiscoveryService(fetcher=mocked_fetcher)
        for country in [self.au, self.uk, self.nz, self.ca, self.my, self.kr]:
            job = svc.discover_country(country)
            self.assertEqual(job.status, DiscoveryJob.STATUS_SUCCESS)

        # Dedup: Monash & Melbourne merged cleanly without keeping stale demo duplicates
        self.assertEqual(University.objects.filter(country=self.au, name__icontains='Monash').count(), 1)
        self.assertEqual(University.objects.filter(country=self.au, name__icontains='Melbourne').count(), 1)
        self.assertFalse(University.objects.get(country=self.au, name__icontains='Monash').is_demo)
        self.assertTrue(University.objects.filter(country=self.ca, name='McGill University').exists())
        self.assertTrue(UniversityAlias.objects.filter(university__country=self.kr, alias_name='SNU').exists())
        self.assertTrue(University.objects.filter(country=self.my, name="Taylor's University").exists())
        self.assertFalse(University.objects.filter(country=self.uk, name='Random Training Limited').exists())

        cov = CountryDiscoveryCoverage.objects.get(country=self.au)
        self.assertGreaterEqual(cov.discovered_university_count, 3)

    def test_02_duplicate_canonical_resolution_http_www_and_run_twice_idempotent(self):
        pages = {
            UniversityDiscoveryService.COUNTRY_SOURCE_SPECS['New Zealand']['source_url']: (
                '<a href="http://www.victoria.ac.nz">Victoria University of Wellington</a>'
                '<a href="https://victoria.ac.nz/study">Te Herenga Waka - Victoria University of Wellington</a>'
            ),
        }

        def mocked_fetcher(url):
            if url.endswith('/robots.txt'):
                return FetchResult(url=url, status=200, body='User-agent: *\nAllow: /')
            return FetchResult(url=url, status=200, body=pages.get(url, ''))

        svc = UniversityDiscoveryService(fetcher=mocked_fetcher)
        job1 = svc.discover_country(self.nz)
        job2 = svc.discover_country(self.nz)
        self.assertEqual(job1.status, DiscoveryJob.STATUS_SUCCESS)
        self.assertEqual(job2.created_count, 0)
        self.assertEqual(
            University.objects.filter(country=self.nz, name__icontains='Victoria University').count(),
            1,
        )

    def test_03_robots_blocked_source_marks_restricted_without_deleting_existing(self):
        def blocked_fetcher(url):
            if url.endswith('/robots.txt'):
                return FetchResult(url=url, status=200, body='User-agent: *\nDisallow: /')
            return FetchResult(url=url, status=200, body='<html></html>')

        before = University.objects.filter(country=self.ca).count()
        svc = UniversityDiscoveryService(fetcher=blocked_fetcher)
        job = svc.discover_country(self.ca)
        self.assertEqual(job.status, DiscoveryJob.STATUS_RESTRICTED)
        self.assertEqual(University.objects.filter(country=self.ca).count(), before)

    def test_04_data_collector_verifies_official_website_and_handles_missing_gracefully(self):
        uni = University.objects.create(
            country=self.au,
            name='Griffith University',
            official_website='https://www.griffith.edu.au',
            is_demo=False,
        )
        pages = {
            'https://www.griffith.edu.au/robots.txt': FetchResult(
                url='https://www.griffith.edu.au/robots.txt', status=200, body='User-agent: *\nAllow: /'
            ),
            'https://www.griffith.edu.au/': FetchResult(
                url='https://www.griffith.edu.au/',
                status=200,
                body=(
                    '<html><head><meta property="og:image" content="/assets/logo.png"></head>'
                    '<body><a href="/admissions">International Admissions</a>'
                    '<a href="/study/courses">Find a degree</a></body></html>'
                ),
            ),
            'https://www.griffith.edu.au/study/courses': FetchResult(
                url='https://www.griffith.edu.au/study/courses',
                status=200,
                body='<html><body><h1>Degrees</h1></body></html>',
            ),
        }

        def mocked_fetcher(url):
            return pages.get(url, FetchResult(url=url, status=404, error='Not found'))

        with patch.object(OfficialDomainVerificationService, 'validate_image_url', return_value=True):
            result = UniversityDataCollector.collect_for_university(uni, max_pages=3, fetcher=mocked_fetcher)

        self.assertTrue(result['domain_verification']['verified'])
        uni.refresh_from_db()
        self.assertEqual(uni.logo_url, 'https://www.griffith.edu.au/assets/logo.png')
        self.assertEqual(uni.admission_website, 'https://www.griffith.edu.au/admissions')

    def test_05_paginated_universities_api_alias_search_and_strict_degree_filtering(self):
        # Bulk-create 18 discovered Canadian universities with relevant courses so pagination triggers (>12)
        for i in range(1, 19):
            u = University.objects.create(
                country=self.ca,
                name=f'Canadian Sample University {i:02d}',
                city='Ottawa' if i == 5 else 'Calgary',
                is_demo=False,
                is_active=True,
            )
            if i != 5:
                Course.objects.create(
                    university=u,
                    name=f'Bachelor of Arts {i:02d}',
                    degree_level=Course.DEGREE_BACHELORS,
                    min_hsc_gpa=Decimal('4.00'),
                    is_approved=True,
                    is_demo=False,
                )
        target_u = University.objects.get(country=self.ca, name='Canadian Sample University 05')
        UniversityAlias.objects.create(
            university=target_u,
            alias_name='CSU Ottawa',
            normalized_alias=University.build_canonical_key('CSU Ottawa'),
        )
        Course.objects.create(
            university=target_u,
            name='Bachelor of Computer Systems',
            degree_level=Course.DEGREE_BACHELORS,
            min_hsc_gpa=Decimal('4.00'),
            is_approved=True,
            is_demo=False,
        )
        Course.objects.create(
            university=target_u,
            name='Master of Applied AI',
            degree_level=Course.DEGREE_MASTERS,
            min_bachelor_cgpa=Decimal('3.20'),
            is_approved=True,
            is_demo=False,
        )

        # Save an HSC-only student profile without IELTS or PTE
        res_save = self.client.post(
            reverse('core:save_profile'),
            valid_payload(bachelor_cgpa='', bachelor_passing_year='', ielts_overall='', pte_overall=''),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res_save.status_code, 200)

        # Page 1 and Page 2 pagination
        p1 = self.client.get(reverse('core:universities_api'), {'country': 'Canada', 'page': 1, 'page_size': 12}).json()
        p2 = self.client.get(reverse('core:universities_api'), {'country': 'Canada', 'page': 2, 'page_size': 12}).json()
        self.assertTrue(p1['ok'])
        self.assertGreaterEqual(p1['total_pages'], 2)
        self.assertEqual(len(p1['results']), 12)
        self.assertGreaterEqual(len(p2['results']), 1)

        # Alias + city search finds target_u cleanly and enforces Bachelor's-only filtering
        alias_search = self.client.get(reverse('core:universities_api'), {'country': 'Canada', 'q': 'CSU Ottawa'}).json()
        self.assertEqual(alias_search['total_count'], 1)
        self.assertEqual(alias_search['results'][0]['name'], 'Canadian Sample University 05')
        self.assertEqual(alias_search['results'][0]['relevant_courses_count'], 1)
        self.assertIn(alias_search['results'][0]['recommendation']['overall_status'], ('potentially_eligible', 'profile_incomplete', 'insufficient_information'))

        # Lazy detail endpoint returns ONLY Bachelor's courses for HSC-only profile
        detail = self.client.get(reverse('core:university_detail_api', kwargs={'slug': target_u.slug})).json()
        self.assertTrue(detail['ok'])
        levels = {c['degree_level'] for c in detail['university']['courses']}
        self.assertEqual(levels, {Course.DEGREE_BACHELORS})

        # Update profile with Bachelor's CGPA -> Master's-only filtering applies consistently
        self.client.post(
            reverse('core:save_profile'),
            valid_payload(bachelor_cgpa='3.50', bachelor_passing_year='2025', ielts_overall=''),
        )
        detail_ms = self.client.get(reverse('core:university_detail_api', kwargs={'slug': target_u.slug})).json()
        self.assertEqual({c['degree_level'] for c in detail_ms['university']['courses']}, {Course.DEGREE_MASTERS})

    def test_06_matching_service_wrapper_ranks_eligible_universities_first(self):
        profile = StudentProfile.objects.create(**{
            'first_name': 'Sadia',
            'last_name': 'Akter',
            'mobile': '+8801811223344',
            'email': 'sadia@example.com',
            'ssc_gpa': Decimal('4.90'),
            'ssc_passing_year': 2019,
            'hsc_gpa': Decimal('4.80'),
            'hsc_passing_year': 2021,
            'bachelor_cgpa': Decimal('3.60'),
            'bachelor_passing_year': 2025,
            'ielts_overall': Decimal('7.0'),
        })
        uni = University.objects.get(country=self.au, name__icontains='Melbourne')
        rec = UniversityMatchingService.match_university(
            profile,
            uni,
            list(uni.courses.filter(is_active=True, is_approved=True)),
            scholarships=list(uni.scholarships.filter(is_active=True)),
        )
        self.assertEqual(rec['university_id'], uni.slug)
        self.assertIn(rec['overall_status'], ('eligible', 'potentially_eligible', 'insufficient_information'))


class Phase8AcceptanceTests14Scenarios(TestCase):
    """Covers all 14 Section 26 acceptance scenarios plus QS ranking & admin API coverage."""

    def setUp(self):
        self.client = Client()
        self.au = Country.objects.get(name='Australia')
        self.kr = Country.objects.get(name='South Korea')
        User = get_user_model()
        self.staff = User.objects.create_user(username='archadmin', password='pw', is_staff=True, is_superuser=True)

        self.uni_match = University.objects.create(
            country=self.au,
            name='Curtin University Official',
            campus_location='Perth',
            official_website='https://www.curtin.edu.au',
            is_demo=False,
            is_active=True,
        )
        self.uni_empty = University.objects.create(
            country=self.au,
            name='Empty University With No Relevant Course',
            campus_location='Adelaide',
            official_website='https://www.emptyuni.edu.au',
            is_demo=False,
            is_active=True,
        )
        self.bs_course = Course.objects.create(
            university=self.uni_match,
            name='Bachelor of Computing Official',
            degree_level=Course.DEGREE_BACHELORS,
            teaching_language=Course.TEACHING_LANG_ENGLISH,
            min_hsc_gpa=Decimal('4.00'),
            min_ielts_overall=Decimal('6.5'),
            tuition_fee=Decimal('38000.00'),
            currency='AUD',
            official_source_url='https://www.curtin.edu.au/study/bachelor-computing',
            verification_date=date(2026, 12, 10),
            is_approved=True,
            is_verified=True,
            is_demo=False,
            is_active=True,
        )
        self.ms_course = Course.objects.create(
            university=self.uni_match,
            name='Master of Computing Official',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language=Course.TEACHING_LANG_ENGLISH,
            min_bachelor_cgpa=Decimal('3.20'),
            min_ielts_overall=Decimal('6.5'),
            min_pte_overall=58,
            academic_background_requirements='Bachelor degree in Computer Science or Computing',
            tuition_fee=Decimal('41500.00'),
            currency='AUD',
            official_source_url='https://www.curtin.edu.au/study/master-computing',
            verification_date=date(2026, 12, 10),
            is_approved=True,
            is_verified=True,
            is_demo=False,
            is_active=True,
        )

    def _save_student(self, **overrides):
        res = self.client.post(
            reverse('core:save_profile'),
            valid_payload(**overrides),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res.status_code, 200)
        return res.json()

    def test_scenario_01_bachelors_without_english(self):
        self._save_student(ssc_gpa='4.80', hsc_gpa='4.70', bachelor_cgpa='', bachelor_passing_year='', ielts_overall='', pte_overall='')
        res = self.client.get(reverse('core:universities_api'), {'country': 'Australia'}).json()
        names = [u['name'] for u in res['results']]
        self.assertIn('Curtin University Official', names)
        self.assertNotIn('Empty University With No Relevant Course', names)
        detail = self.client.get(reverse('core:university_detail_api', kwargs={'slug': self.uni_match.slug})).json()
        courses = detail['university']['courses']
        self.assertTrue(all(c['degree_level'] == Course.DEGREE_BACHELORS for c in courses))
        bs = next(c for c in courses if c['id'] == self.bs_course.pk)
        self.assertEqual(bs['eligibility']['overall_status'], 'profile_incomplete')

    def test_scenario_02_to_06_ielts_pte_and_failed_ielts(self):
        # Test 2: Bachelor + IELTS 6.5 -> Profile Match
        self._save_student(ssc_gpa='5.00', hsc_gpa='4.80', ielts_overall='6.5', pte_overall='')
        det_bs = self.client.get(reverse('core:course_detail_api', kwargs={'course_id': self.bs_course.pk})).json()
        self.assertEqual(det_bs['course']['eligibility']['overall_status'], 'eligible')
        self.assertEqual(det_bs['course']['eligibility']['status_label'], 'Verified Match')

        # Test 3: Master + IELTS 6.5 (with matching subject)
        self._save_student(bachelor_cgpa='3.85', bachelor_passing_year='2025', bachelor_subject_raw='Computer Science', ielts_overall='6.5', pte_overall='')
        det_ms = self.client.get(reverse('core:course_detail_api', kwargs={'course_id': self.ms_course.pk})).json()
        self.assertEqual(det_ms['course']['eligibility']['overall_status'], 'eligible')

        # Test 4: Master + PTE 65 only (with matching subject)
        self._save_student(bachelor_cgpa='3.50', bachelor_passing_year='2025', bachelor_subject_raw='Computer Science', ielts_overall='', pte_overall='65')
        det_pte = self.client.get(reverse('core:course_detail_api', kwargs={'course_id': self.ms_course.pk})).json()
        self.assertEqual(det_pte['course']['eligibility']['overall_status'], 'eligible')

        # Test 5: Master without IELTS/PTE
        self._save_student(bachelor_cgpa='3.80', bachelor_passing_year='2025', ielts_overall='', pte_overall='')
        res_empty_eng = self.client.get(reverse('core:universities_api'), {'country': 'Australia'}).json()
        self.assertTrue(any(u['name'] == 'Curtin University Official' for u in res_empty_eng['results']))

        # Test 6: IELTS 5.5 < 6.5 -> Language Requirement Not Met, excluded from default listing, no invented MOI waiver
        self._save_student(bachelor_cgpa='3.80', bachelor_passing_year='2025', ielts_overall='5.5', pte_overall='')
        det_fail = self.client.get(reverse('core:course_detail_api', kwargs={'course_id': self.ms_course.pk})).json()
        self.assertEqual(det_fail['course']['eligibility']['internal_status'], 'LANGUAGE_REQUIREMENT_NOT_MET')
        self.assertFalse(det_fail['course']['eligibility']['is_eligible_for_display'])
        self.assertNotIn('MOI Accepted', ' '.join(det_fail['course']['eligibility']['reasons']))

    def test_scenario_07_to_09_exclusion_moi_and_unranked_qs(self):
        # Test 7: University with no matching Master course is excluded
        self._save_student(bachelor_cgpa='3.85', bachelor_passing_year='2025', ielts_overall='7.0')
        res = self.client.get(reverse('core:universities_api'), {'country': 'Australia'}).json()
        self.assertNotIn('Empty University With No Relevant Course', [u['name'] for u in res['results']])

        # Test 8: Missing MOI policy stays unavailable cleanly
        self.assertEqual(self.ms_course.moi_policy, Course.MOI_UNAVAILABLE)

        # Test 9: Unranked university still participates in admission matching & tracks QS via sync_qs_rankings
        qs_json = json_payload = (
            '{"edition": 2027, "score_nodes": ['
            '{"title": "Curtin University Official", "country": "Australia", "rank_display": "174-180", "path": "/universities/curtin"}'
            ']}'
        )
        qs_res = sync_qs_rankings(
            fetcher=lambda u: FetchResult(url=u, status=200, body=qs_json if 'topuniversities' in u else 'User-agent: *\nAllow: /')
        )
        self.assertEqual(qs_res['status'], 'success')
        self.uni_match.refresh_from_db()
        self.assertEqual(self.uni_match.qs_rank_display, '174-180')
        self.assertEqual(self.uni_match.ranking_status, University.RANKING_RANKED)
        self.assertTrue(UniversityRanking.objects.filter(university=self.uni_match, ranking_edition='2027').exists())

    def test_scenario_10_to_14_fee_change_discontinued_korean_and_admin_apis(self):
        # Test 10 & 11: Fee update auto-sync + Course discontinued preserves history
        self.uni_match.sync_update_policy = POLICY_AUTO_UPDATE
        self.uni_match.save(update_fields=['sync_update_policy'])
        FeePage = (
            '<html><body><h1>Master of Computing Official</h1>'
            '<p>International tuition fee 2027: AUD 44,200</p>'
            '<p>IELTS Academic overall 6.5</p></body></html>'
        )
        run1 = run_university_discovery_sync(
            self.uni_match,
            fetcher=lambda u: FetchResult(
                url=u,
                status=200,
                body='User-agent: *\nAllow: /' if u.endswith('/robots.txt') else FeePage if 'master-computing' in u else '<html></html>',
            ),
            request_delay=0,
            max_pages=5,
            auto_publish=True,
        )
        self.assertEqual(run1.status, SourceSyncRun.STATUS_SUCCESS)
        self.ms_course.refresh_from_db()
        self.assertEqual(self.ms_course.tuition_fee, Decimal('44200.00'))
        self.assertTrue(TuitionFee.objects.filter(course=self.ms_course, annual_fee=Decimal('44200.00')).exists())
        self.assertTrue(SynchronizationJob.objects.filter(university=self.uni_match).exists())

        # Discontinued page -> soft deactivated with history
        run_university_discovery_sync(
            self.uni_match,
            fetcher=lambda u: FetchResult(
                url=u,
                status=200,
                body='User-agent: *\nAllow: /' if u.endswith('/robots.txt') else '<p>This course is discontinued and no longer offered to new students.</p>' if 'master-computing' in u else '<html></html>',
            ),
            request_delay=0,
            max_pages=5,
        )
        self.ms_course.refresh_from_db()
        self.assertFalse(self.ms_course.is_active)
        self.assertEqual(self.ms_course.course_status, Course.COURSE_STATUS_DISCONTINUED)

        # Test 14: South Korean normalization retains original meaning and Korean terms
        kr_text = normalize_korean_academic_text('석사 입학요강 등록금 5,200,000 KRW 장학금 IELTS 6.0')
        self.assertIn('tuition', kr_text)
        extracted_kr = AiAssistedExtractor.extract_structured_fields(
            '석사 International tuition fee KRW 5,200,000 IELTS 6.0 Duration: 2 years',
            'https://kaist.ac.kr/grad/cs',
            degree_level='masters',
        )
        self.assertEqual(extracted_kr['english'][0]['minimum_overall_score'], Decimal('6.0'))
        self.assertEqual(extracted_kr['tuition']['currency'], 'KRW')

        # Admin coverage & REST API endpoints protected by staff auth
        self.assertEqual(self.client.get(reverse('core:api_admin_discovery_coverage')).status_code, 302)
        self.client.force_login(self.staff)
        cov_json = self.client.get(reverse('core:api_admin_discovery_coverage')).json()
        self.assertTrue(cov_json['ok'])
        self.assertEqual(self.client.get(reverse('core:api_countries')).status_code, 200)


class Phase9EnterpriseCrawlerUpgradeTests(TestCase):
    """Covers subdomain scoping, URL-slug degree classification, multi-course listing cards, and 28-metric coverage."""

    def setUp(self):
        self.uk, _ = Country.objects.get_or_create(slug='united-kingdom', defaults={'name': 'United Kingdom', 'display_order': 2})
        self.ca, _ = Country.objects.get_or_create(slug='canada', defaults={'name': 'Canada', 'display_order': 3})
        User = get_user_model()
        self.staff = User.objects.create_user(username='enterprise_admin', password='pw', is_staff=True)
        self.uni_ca = University.objects.create(
            country=self.ca,
            name='University of Toronto Test',
            slug='utoronto-test',
            official_website='https://www.utoronto.ca/',
            official_domain='utoronto.ca',
            course_catalogue_url='https://www.utoronto.ca/academics/graduate-programs',
            logo_url='https://www.utoronto.ca/logo.png',
            qs_ranking=25,
            is_demo=False,
        )
        self.uni_uk = University.objects.create(
            country=self.uk,
            name='University of Sheffield Test',
            slug='sheffield-test',
            official_website='https://www.sheffield.ac.uk/',
            official_domain='sheffield.ac.uk',
            course_catalogue_url='https://sheffield.ac.uk/postgraduate/taught/courses/2027',
            is_demo=False,
        )

    def test_registrable_domain_and_sibling_subdomain_scoping(self):
        self.assertEqual(registrable_domain('https://courses.leeds.ac.uk/program/cs'), 'leeds.ac.uk')
        self.assertEqual(registrable_domain('https://sgs.utoronto.ca/programs/'), 'utoronto.ca')
        self.assertEqual(registrable_domain('https://study.uq.edu.au/study-options/programs'), 'uq.edu.au')
        self.assertEqual(registrable_domain('https://en.snu.ac.kr/academics/programs'), 'snu.ac.kr')

        self.assertTrue(_same_domain('https://courses.leeds.ac.uk/x', 'https://www.leeds.ac.uk/'))
        self.assertTrue(_same_domain('https://sgs.utoronto.ca/a', 'https://www.utoronto.ca/b'))
        self.assertFalse(_same_domain('https://evil-leeds.ac.uk.attacker.com/', 'https://www.leeds.ac.uk/'))

    def test_degree_classification_suffixes_slugs_and_lab_exclusion(self):
        self.assertEqual(classify_degree_level('Computer Science BSc (Hons)')[0], Course.DEGREE_BACHELORS)
        self.assertEqual(classify_degree_level('Applied Computing (MScAC)')[0], Course.DEGREE_MASTERS)
        self.assertEqual(classify_degree_level('Master of Data Science')[0], Course.DEGREE_MASTERS)
        self.assertEqual(
            classify_degree_level('Advanced Computer Science', 'https://sheffield.ac.uk/postgraduate/taught/courses/2027/advanced-computer-science-msc')[0],
            Course.DEGREE_MASTERS,
        )
        self.assertEqual(
            classify_degree_level('Civil Engineering', 'https://sheffield.ac.uk/undergraduate/courses/2027/civil-engineering-beng')[0],
            Course.DEGREE_BACHELORS,
        )
        self.assertIsNone(classify_degree_level('MARCH Lab')[0])
        self.assertIsNone(classify_degree_level('Computer Science PhD', 'https://sheffield.ac.uk/postgraduate/research/cs-phd')[0])

    def test_multi_course_listing_cards_and_url_clamping_without_merging(self):
        listing_html = '''
        <html><body>
          <div class="card-header">
            <a href="#" class="nav-accordion">Applied Computing</a>
            <div class="card-header-body">
              <b>Master of Science in Applied Computing</b>
              <span class="campus">St. George campus</span>
            </div>
          </div>
          <div class="card-body collapse">
            <a href="https://sgs.calendar.utoronto.ca/degree/Computer-Science">View program details</a>
          </div>
          <div class="card-header">
            <a href="#" class="nav-accordion">Data Science</a>
            <div class="card-header-body">
              <b>Master of Science</b>
            </div>
          </div>
          <div class="card-body collapse">
            <a href="https://sgs.calendar.utoronto.ca/degree/Computer-Science">View program details</a>
          </div>
          <div class="card-header">
            <a href="#" class="nav-accordion">Accounting</a>
            <div class="card-header-body">
              <b>Bachelor of Commerce</b>
            </div>
          </div>
          <div class="card-body collapse">
            <a href="https://www.utoronto.ca/academics/undergraduate-programs">View program details</a>
          </div>
        </body></html>
        '''
        run = run_university_discovery_sync(
            self.uni_ca,
            fetcher=lambda u: FetchResult(
                url=u,
                status=200,
                body='User-agent: *\nAllow: /' if u.endswith('/robots.txt') else listing_html,
            ),
            max_pages=2,
            request_delay=0,
            auto_publish=True,
        )
        self.assertEqual(run.status, SourceSyncRun.STATUS_SUCCESS)
        self.assertEqual(Course.objects.filter(university=self.uni_ca, is_active=True, degree_level=Course.DEGREE_MASTERS).count(), 2)
        self.assertEqual(Course.objects.filter(university=self.uni_ca, is_active=True, degree_level=Course.DEGREE_BACHELORS).count(), 1)

        long_url = 'https://www.utoronto.ca/programs/cs?' + ('q=1&' * 60)
        clamped = _clamp_source_url(long_url)
        self.assertLessEqual(len(clamped), 200)
        self.assertEqual(clamped, 'https://www.utoronto.ca/programs/cs')

        # PTE parser must never capture '20' from years like '2026' or '2027'
        from .services.ai_extractor import AiAssistedExtractor
        pte_year_noise = AiAssistedExtractor.extract_structured_fields(
            'PTE Academic requirements for 2026/2027 entry. Official score 62 overall.',
            'https://sheffield.ac.uk/postgraduate/taught/courses/2027/cs-msc',
        )
        self.assertFalse(any(e['test_type'] == 'PTE' and e['minimum_overall_score'] == Decimal('20') for e in pte_year_noise['english']))

    def test_28_metric_coverage_reconciliation_and_strict_degree_hiding(self):
        from .source_adapters import reconcile_country_university_coverage
        from .views import _build_catalog_payload

        before_ca = reconcile_country_university_coverage(self.ca)
        before_both = before_ca.both_levels_universities_count
        before_b = before_ca.bachelors_courses_count
        before_m = before_ca.masters_courses_count
        before_logos = before_ca.verified_logos_count
        before_qs = before_ca.qs_matched_count
        before_ielts = before_ca.courses_with_ielts_count
        before_pte = before_ca.courses_with_pte_count
        before_intake = before_ca.courses_with_intake_count

        Course.objects.create(
            university=self.uni_ca,
            name='Master of Applied Computing',
            degree_level=Course.DEGREE_MASTERS,
            min_ielts_overall=Decimal('7.0'),
            intake='September',
            official_source_url='https://www.utoronto.ca/academics/graduate-programs',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        Course.objects.create(
            university=self.uni_ca,
            name='Bachelor of Commerce',
            degree_level=Course.DEGREE_BACHELORS,
            min_pte_overall=65,
            official_source_url='https://www.utoronto.ca/academics/undergraduate-programs',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        Course.objects.create(
            university=self.uni_uk,
            name='Master of Data Science',
            degree_level=Course.DEGREE_MASTERS,
            official_source_url='https://sheffield.ac.uk/postgraduate/taught/courses/2027/data-science-msc',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )

        cov_ca = reconcile_country_university_coverage(self.ca)
        self.assertEqual(cov_ca.both_levels_universities_count, before_both + 1)
        self.assertEqual(cov_ca.bachelors_courses_count, before_b + 1)
        self.assertEqual(cov_ca.masters_courses_count, before_m + 1)
        self.assertEqual(cov_ca.verified_logos_count, before_logos)
        self.assertEqual(cov_ca.qs_matched_count, before_qs)
        self.assertEqual(cov_ca.courses_with_ielts_count, before_ielts + 1)
        self.assertEqual(cov_ca.courses_with_pte_count, before_pte + 1)
        self.assertEqual(cov_ca.courses_with_intake_count, before_intake + 1)

        # Student without Bachelor's must ONLY get universities offering Bachelor's courses (self.uni_ca, NOT self.uni_uk)
        hsc_profile = StudentProfile.objects.create(
            first_name='A',
            last_name='B',
            mobile='01711112222',
            email='ab@example.com',
            ssc_gpa=Decimal('5.00'),
            ssc_passing_year=2021,
            hsc_gpa=Decimal('5.00'),
            hsc_passing_year=2023,
        )
        payload = _build_catalog_payload(student_profile=hsc_profile, only_with_courses=True)
        uni_names = [u['name'] for u in payload['universities']]
        self.assertIn('University of Toronto Test', uni_names)
        self.assertNotIn('University of Sheffield Test', uni_names)

        # Admin coverage JSON exposes the expanded fields
        self.client.force_login(self.staff)
        res_json = self.client.get(reverse('core:api_admin_discovery_coverage')).json()
        ca_row = next(r for r in res_json['countries'] if r['country'] == 'Canada')
        self.assertEqual(ca_row['bachelors_courses'], before_b + 1)
        self.assertEqual(ca_row['masters_courses'], before_m + 1)
        self.assertGreaterEqual(ca_row['verified_logos'], 1)
        self.assertGreaterEqual(ca_row['qs_matched'], 1)

    def test_country_flag_assets_and_api_urls(self):
        import os
        from django.conf import settings

        res = self.client.get(reverse('core:api_countries'))
        self.assertEqual(res.status_code, 200)
        data = res.json()
        expected_codes = {
            'australia': 'au',
            'united-kingdom': 'gb',
            'canada': 'ca',
            'new-zealand': 'nz',
            'malaysia': 'my',
            'south-korea': 'kr',
        }
        for row in data['countries']:
            code = expected_codes.get(row['slug'])
            if code:
                self.assertIn(f'flags/{code}.svg', row['flag_url'])
                svg_path = os.path.join(settings.BASE_DIR, 'static', 'core', 'flags', f'{code}.svg')
                self.assertTrue(os.path.isfile(svg_path))

    def test_manchester_az_list_detail_extraction_and_locked_audit(self):
        from .course_discovery import _classify_link_priority, enrich_university_course_details
        from .source_adapters import get_source_adapter

        self.assertEqual(
            _classify_link_priority('https://www.manchester.ac.uk/study/masters/courses/list/basic/', {'text': 'simple A-Z list of courses'}),
            'catalogue',
        )
        self.assertEqual(
            _classify_link_priority('https://www.manchester.ac.uk/study/undergraduate/courses/2027/basic/', {'text': 'A-Z'}),
            'catalogue',
        )
        self.assertIsNone(classify_degree_level("Taught master's Courses")[0])

        man_detail_html = '''
        <html><body>
          <h1>MSc Advanced Computer Science</h1>
          <p>Duration: 12 months full-time</p>
          <p>Commencing of the course, which is the first day of Welcome Week.</p>
          <p>For entry in the academic year beginning September 2027, the tuition fees are as follows:</p>
          <p>UK students (per annum): £17,600</p>
          <p>International, including EU, students (per annum): £41,400</p>
          <p>IELTS\n: overall score of 7.0 with no subskill below 6.5.</p>
          <p>Pearson PTE\n: at least 76 overall with no subskill below 70.</p>
        </body></html>
        '''
        adapter = get_source_adapter('generic_official')
        parsed, skip_r, _ = adapter.parse_program_response(
            FetchResult(
                url='https://www.manchester.ac.uk/study/masters/courses/list/21573/msc-advanced-computer-science/',
                status=200,
                body=man_detail_html,
            )
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed['tuition_fee'], Decimal('41400.00'))
        self.assertEqual(parsed['currency'], 'GBP')
        self.assertEqual(parsed['intake'], 'September 2027')
        self.assertEqual(parsed['min_ielts_overall'], Decimal('7.0'))
        self.assertEqual(parsed['min_pte_overall'], 76)

        # Locked tuition_fee must remain untouched during enrich_university_course_details
        locked_course = Course.objects.create(
            university=self.uni_uk,
            name='Advanced Computer Science MSc',
            degree_level=Course.DEGREE_MASTERS,
            tuition_fee=Decimal('39000.00'),
            currency='GBP',
            official_source_url='https://sheffield.ac.uk/postgraduate/taught/courses/2027/advanced-computer-science-msc',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        FieldSyncPolicy.objects.create(
            university=self.uni_uk,
            field_name='tuition_fee',
            policy=POLICY_LOCKED,
        )
        audit = enrich_university_course_details(
            self.uni_uk,
            max_courses=5,
            request_delay=0.0,
            fetcher=lambda u: FetchResult(url=u, status=200, body=man_detail_html),
        )
        locked_course.refresh_from_db()
        self.assertEqual(locked_course.tuition_fee, Decimal('39000.00'))
        self.assertEqual(locked_course.intake, 'September 2027')
        self.assertGreaterEqual(audit['courses_extracted'], 1)


class SubjectMajorAndRecommendationTests(TestCase):
    """Tests for Subject / Major profile field, taxonomy normalization, and Tests A-G matching."""

    @classmethod
    def setUpTestData(cls):
        from .services.subject_taxonomy import ensure_subject_taxonomy

        ensure_subject_taxonomy()
        cls.uk, _ = Country.objects.get_or_create(
            slug='united-kingdom',
            defaults={'name': 'United Kingdom', 'display_name': 'UK', 'display_order': 2, 'is_active': True},
        )
        cls.au, _ = Country.objects.get_or_create(
            slug='australia',
            defaults={'name': 'Australia', 'display_name': 'Australia', 'display_order': 1, 'is_active': True},
        )
        cls.manchester = University.objects.create(
            country=cls.uk,
            name='Manchester Test University',
            slug='manchester-test-uni',
            qs_ranking=34,
            official_website='https://www.manchester.ac.uk',
            official_domain='manchester.ac.uk',
            recognition_status=University.RECOGNITION_RECOGNIZED,
            is_demo=False,
            is_active=True,
        )
        cls.monash = University.objects.create(
            country=cls.au,
            name='Monash Test University',
            slug='monash-test-uni',
            qs_ranking=37,
            official_website='https://www.monash.edu',
            official_domain='monash.edu',
            recognition_status=University.RECOGNITION_RECOGNIZED,
            is_demo=False,
            is_active=True,
        )

        # Bachelor course (for HSC-only Test E)
        cls.bsc_cs = Course.objects.create(
            university=cls.manchester,
            name='BSc Computer Science',
            degree_level=Course.DEGREE_BACHELORS,
            min_hsc_gpa=Decimal('4.00'),
            min_ielts_overall=Decimal('6.5'),
            official_source_url='https://www.manchester.ac.uk/study/undergraduate/courses/bsc-cs/',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )

        # Master's courses covering CS, Data Science, MBA (work exp), Intl Business, Civil Eng, EEE, TESOL, Conversion IT, Ambiguous
        cls.msc_cs = Course.objects.create(
            university=cls.manchester,
            name='MSc Computer Science',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language=Course.TEACHING_LANG_ENGLISH,
            min_bachelor_cgpa=Decimal('3.00'),
            min_ielts_overall=Decimal('6.5'),
            academic_background_requirements='2:1 honours degree in Computer Science or closely related computing discipline',
            official_source_url='https://www.manchester.ac.uk/study/masters/msc-cs/',
            verification_date=date(2026, 12, 10),
            is_verified=True,
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        AcademicRequirement.objects.create(
            course=cls.msc_cs,
            applicant_country='International',
            qualification_level=Course.DEGREE_MASTERS,
            accepted_disciplines=['Computer Science', 'Computer Science and Engineering', 'Software Engineering'],
            related_disciplines=['Artificial Intelligence', 'Data Science', 'Mathematics'],
            official_source_url='https://www.manchester.ac.uk/study/masters/msc-cs/',
            supporting_text='2:1 honours degree in Computer Science or closely related computing discipline',
        )

        cls.msc_ds = Course.objects.create(
            university=cls.monash,
            name='Master of Data Science',
            degree_level=Course.DEGREE_MASTERS,
            min_bachelor_cgpa=Decimal('3.00'),
            min_ielts_overall=Decimal('6.5'),
            academic_background_requirements='Bachelor degree in Data Science, Mathematics, Statistics, or cognate IT field',
            official_source_url='https://www.monash.edu/study/courses/mds',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        AcademicRequirement.objects.create(
            course=cls.msc_ds,
            applicant_country='International',
            qualification_level=Course.DEGREE_MASTERS,
            accepted_disciplines=['Data Science', 'Mathematics', 'Statistics'],
            related_disciplines=['Computer Science', 'Computer Science and Engineering', 'Business Analytics'],
            official_source_url='https://www.monash.edu/study/courses/mds',
            supporting_text='Bachelor degree in Data Science, Mathematics, Statistics, or cognate IT field',
        )

        cls.mba_exec = Course.objects.create(
            university=cls.manchester,
            name='Master of Business Administration (MBA)',
            degree_level=Course.DEGREE_MASTERS,
            min_bachelor_cgpa=Decimal('3.00'),
            min_ielts_overall=Decimal('6.5'),
            academic_background_requirements='Bachelor degree in Business Administration or related discipline plus 3 years professional work experience',
            official_source_url='https://www.manchester.ac.uk/study/masters/mba/',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        AcademicRequirement.objects.create(
            course=cls.mba_exec,
            applicant_country='International',
            qualification_level=Course.DEGREE_MASTERS,
            accepted_disciplines=['Business Administration', 'Management', 'Finance', 'Economics'],
            work_experience_requirement='3 years managerial or professional work experience',
            official_source_url='https://www.manchester.ac.uk/study/masters/mba/',
            supporting_text='Requires 3 years work experience and upper second-class degree.',
        )

        cls.msc_intl_bus = Course.objects.create(
            university=cls.manchester,
            name='MSc International Business and Management',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language=Course.TEACHING_LANG_ENGLISH,
            min_bachelor_cgpa=Decimal('3.00'),
            min_ielts_overall=Decimal('6.5'),
            academic_background_requirements='Honours degree in Business Administration, Management, Economics or Finance',
            official_source_url='https://www.manchester.ac.uk/study/masters/msc-ibm/',
            verification_date=date(2026, 12, 10),
            is_verified=True,
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        AcademicRequirement.objects.create(
            course=cls.msc_intl_bus,
            applicant_country='International',
            qualification_level=Course.DEGREE_MASTERS,
            accepted_disciplines=['Business Administration', 'Management', 'International Business'],
            related_disciplines=['Economics', 'Finance', 'Marketing'],
            official_source_url='https://www.manchester.ac.uk/study/masters/msc-ibm/',
            supporting_text='Honours degree in Business Administration, Management, Economics or Finance',
        )

        cls.msc_civil = Course.objects.create(
            university=cls.manchester,
            name='MSc Structural Engineering',
            degree_level=Course.DEGREE_MASTERS,
            min_bachelor_cgpa=Decimal('3.00'),
            min_ielts_overall=Decimal('6.5'),
            academic_background_requirements='Honours degree in Civil Engineering',
            official_source_url='https://www.manchester.ac.uk/study/masters/msc-civil/',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        AcademicRequirement.objects.create(
            course=cls.msc_civil,
            applicant_country='International',
            qualification_level=Course.DEGREE_MASTERS,
            accepted_disciplines=['Civil Engineering'],
            official_source_url='https://www.manchester.ac.uk/study/masters/msc-civil/',
            supporting_text='Honours degree in Civil Engineering',
        )

        cls.msc_eee = Course.objects.create(
            university=cls.manchester,
            name='MSc Electrical Power Systems Engineering',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language=Course.TEACHING_LANG_ENGLISH,
            min_bachelor_cgpa=Decimal('3.00'),
            min_ielts_overall=Decimal('6.5'),
            academic_background_requirements='Honours degree in Electrical and Electronic Engineering',
            official_source_url='https://www.manchester.ac.uk/study/masters/msc-eee/',
            verification_date=date(2026, 12, 10),
            is_verified=True,
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        AcademicRequirement.objects.create(
            course=cls.msc_eee,
            applicant_country='International',
            qualification_level=Course.DEGREE_MASTERS,
            accepted_disciplines=['Electrical and Electronic Engineering'],
            related_disciplines=['Electronics and Communication Engineering', 'Electrical and Computer Engineering'],
            official_source_url='https://www.manchester.ac.uk/study/masters/msc-eee/',
            supporting_text='Honours degree in Electrical and Electronic Engineering',
        )

        cls.ma_tesol = Course.objects.create(
            university=cls.manchester,
            name='MA TESOL (Teaching English to Speakers of Other Languages)',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language=Course.TEACHING_LANG_ENGLISH,
            min_bachelor_cgpa=Decimal('3.00'),
            min_ielts_overall=Decimal('6.5'),
            academic_background_requirements='Honours degree in English, English Literature, or Education',
            official_source_url='https://www.manchester.ac.uk/study/masters/ma-tesol/',
            verification_date=date(2026, 12, 10),
            is_verified=True,
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        AcademicRequirement.objects.create(
            course=cls.ma_tesol,
            applicant_country='International',
            qualification_level=Course.DEGREE_MASTERS,
            accepted_disciplines=['English', 'English Literature', 'Education'],
            official_source_url='https://www.manchester.ac.uk/study/masters/ma-tesol/',
            supporting_text='Honours degree in English, English Literature, or Education',
        )

        cls.msc_conv = Course.objects.create(
            university=cls.monash,
            name='Master of Information Technology (Conversion)',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language=Course.TEACHING_LANG_ENGLISH,
            min_bachelor_cgpa=Decimal('3.00'),
            min_ielts_overall=Decimal('6.5'),
            academic_background_requirements='Conversion course open to graduates from any discipline with no prior computing required',
            official_source_url='https://www.monash.edu/study/courses/mit-conv',
            verification_date=date(2026, 12, 10),
            is_verified=True,
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        AcademicRequirement.objects.create(
            course=cls.msc_conv,
            applicant_country='International',
            qualification_level=Course.DEGREE_MASTERS,
            any_discipline=True,
            conversion_course=True,
            official_source_url='https://www.monash.edu/study/courses/mit-conv',
            supporting_text='Conversion programme open to any discipline.',
        )

        cls.msc_ambig = Course.objects.create(
            university=cls.manchester,
            name='MSc Interdisciplinary Innovation Studies',
            degree_level=Course.DEGREE_MASTERS,
            min_bachelor_cgpa=Decimal('3.00'),
            min_ielts_overall=Decimal('6.5'),
            official_source_url='https://www.manchester.ac.uk/study/masters/msc-interdisc/',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )

    def _base_profile_payload(self, **overrides):
        data = {
            'first_name': 'Nadia',
            'last_name': 'Rahman',
            'mobile': '+8801712345678',
            'email': 'nadia@example.com',
            'ssc_gpa': '4.80',
            'ssc_passing_year': '2018',
            'hsc_gpa': '4.75',
            'hsc_passing_year': '2020',
            'bachelor_cgpa': '3.45',
            'bachelor_passing_year': '2024',
            'bachelor_subject_raw': '',
            'ielts_overall': '6.5',
            'pte_overall': '',
        }
        data.update(overrides)
        return data

    def test_taxonomy_and_normalization_abbreviations(self):
        from .services.subject_taxonomy import normalize_subject

        self.assertGreaterEqual(SubjectTaxonomy.objects.filter(is_active=True).count(), 60)
        self.assertEqual(normalize_subject('CSE')['canonical_name'], 'Computer Science and Engineering')
        self.assertEqual(normalize_subject('CS')['canonical_name'], 'Computer Science')
        self.assertEqual(normalize_subject('BBA')['canonical_name'], 'Business Administration')
        self.assertEqual(normalize_subject('EEE')['canonical_name'], 'Electrical and Electronic Engineering')
        self.assertEqual(normalize_subject('SWE')['canonical_name'], 'Software Engineering')
        self.assertEqual(normalize_subject('IT')['canonical_name'], 'Information Technology')
        custom = normalize_subject('Quantum Mechatronic Bioethics')
        self.assertEqual(custom['confidence'], 'custom')
        self.assertEqual(custom['normalized'], 'Quantum Mechatronic Bioethics')

    def test_profile_form_placement_optional_matrix_and_persistence(self):
        home_resp = self.client.get(reverse('core:home'))
        self.assertEqual(home_resp.status_code, 200)
        html = home_resp.content.decode('utf-8')
        idx_bach = html.index("Bachelor's qualification")
        idx_subj = html.index('id="bachelorSubject"')
        idx_eng = html.index('English language proficiency')
        self.assertLess(idx_bach, idx_subj)
        self.assertLess(idx_subj, idx_eng)
        self.assertIn("Add your Bachelor's subject or major to receive more relevant Master's course recommendations.", html)
        self.assertIn('id="study-subject-suggestions"', html)

        # Autocomplete suggestion API
        suggest_resp = self.client.get(reverse('core:api_subjects_suggest'), {'q': 'CSE'})
        self.assertEqual(suggest_resp.status_code, 200)
        self.assertTrue(any('Computer Science and Engineering' in item['canonical_name'] for item in suggest_resp.json()['suggestions']))

        # 1. Valid save with CGPA + Year + Subject = CSE + empty PTE/IELTS
        res = self.client.post(
            reverse('core:save_profile'),
            data=self._base_profile_payload(bachelor_subject_raw='CSE', ielts_overall='', pte_overall=''),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res.status_code, 200)
        prof_json = res.json()['profile']
        self.assertEqual(prof_json['bachelor_subject_raw'], 'CSE')
        self.assertEqual(prof_json['bachelor_subject_normalized'], 'Computer Science and Engineering')
        self.assertEqual(prof_json['bachelor_subject_match_confidence'], 'abbreviation')

        # Reload session profile
        cur_resp = self.client.get(reverse('core:current_profile'))
        self.assertEqual(cur_resp.json()['bachelor_subject_normalized'], 'Computer Science and Engineering')

        # 2. Validation: Subject provided while Bachelor CGPA + Year both empty -> prompts for Bachelor qualification
        client2 = self.client.__class__()
        err_resp = client2.post(
            reverse('core:save_profile'),
            data=self._base_profile_payload(bachelor_cgpa='', bachelor_passing_year='', bachelor_subject_raw='BBA'),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(err_resp.status_code, 400)
        self.assertIn('bachelor_cgpa', err_resp.json()['errors'])

        # 3. Validation: CGPA provided + Year empty + Subject provided -> missing passing year
        err_year = client2.post(
            reverse('core:save_profile'),
            data=self._base_profile_payload(bachelor_passing_year='', bachelor_subject_raw='BBA'),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(err_year.status_code, 400)
        self.assertIn('bachelor_passing_year', err_year.json()['errors'])

    def test_recommendation_scenarios_a_through_g(self):
        from .eligibility import evaluate_course_eligibility

        # Test A: Bachelor's CGPA 3.45 + CSE
        prof_a = StudentProfile.objects.create(
            first_name='Tariq', last_name='CSE', mobile='+8801711111111', email='a@example.com',
            ssc_gpa=Decimal('5.00'), ssc_passing_year=2017, hsc_gpa=Decimal('4.90'), hsc_passing_year=2019,
            bachelor_cgpa=Decimal('3.45'), bachelor_passing_year=2024,
            bachelor_subject_raw='CSE', bachelor_subject_normalized='Computer Science and Engineering',
            ielts_overall=Decimal('6.5'),
        )
        ev_cs = evaluate_course_eligibility(prof_a, self.msc_cs)
        ev_ds = evaluate_course_eligibility(prof_a, self.msc_ds)
        ev_civil = evaluate_course_eligibility(prof_a, self.msc_civil)
        self.assertEqual(ev_cs['overall_status'], EligibilityResult.STATUS_ELIGIBLE)
        self.assertEqual(ev_cs['subject_category_label'], 'Strong Academic Match')
        self.assertEqual(ev_ds['subject_category_label'], 'Related Subject Match')
        self.assertEqual(ev_civil['overall_status'], EligibilityResult.STATUS_NOT_ELIGIBLE)
        self.assertEqual(ev_civil['subject_category_label'], 'Does Not Currently Meet Published Requirements')

        # Test B: Bachelor's CGPA 3.40 + BBA
        prof_b = StudentProfile.objects.create(
            first_name='Sadia', last_name='BBA', mobile='+8801722222222', email='b@example.com',
            ssc_gpa=Decimal('4.70'), ssc_passing_year=2017, hsc_gpa=Decimal('4.60'), hsc_passing_year=2019,
            bachelor_cgpa=Decimal('3.40'), bachelor_passing_year=2024,
            bachelor_subject_raw='BBA', bachelor_subject_normalized='Business Administration',
            ielts_overall=Decimal('6.5'),
        )
        ev_ibm = evaluate_course_eligibility(prof_b, self.msc_intl_bus)
        ev_mba = evaluate_course_eligibility(prof_b, self.mba_exec)
        ev_bba_cs = evaluate_course_eligibility(prof_b, self.msc_cs)
        self.assertEqual(ev_ibm['overall_status'], EligibilityResult.STATUS_ELIGIBLE)
        self.assertEqual(ev_ibm['subject_category_label'], 'Strong Academic Match')
        self.assertEqual(ev_mba['subject_category_label'], 'Potential Match — Additional Requirements')
        self.assertEqual(ev_bba_cs['overall_status'], EligibilityResult.STATUS_NOT_ELIGIBLE)

        # Test C: Bachelor's CGPA 3.10 + English
        prof_c = StudentProfile.objects.create(
            first_name='Farhana', last_name='ENG', mobile='+8801733333333', email='c@example.com',
            ssc_gpa=Decimal('4.50'), ssc_passing_year=2017, hsc_gpa=Decimal('4.50'), hsc_passing_year=2019,
            bachelor_cgpa=Decimal('3.10'), bachelor_passing_year=2024,
            bachelor_subject_raw='English', bachelor_subject_normalized='English',
            ielts_overall=Decimal('6.5'),
        )
        ev_tesol = evaluate_course_eligibility(prof_c, self.ma_tesol)
        ev_eng_cs = evaluate_course_eligibility(prof_c, self.msc_cs)
        self.assertEqual(ev_tesol['overall_status'], EligibilityResult.STATUS_ELIGIBLE)
        self.assertEqual(ev_tesol['subject_category_label'], 'Strong Academic Match')
        self.assertEqual(ev_eng_cs['overall_status'], EligibilityResult.STATUS_NOT_ELIGIBLE)

        # Test D: Bachelor's CGPA 3.30 + Subject Empty
        prof_d = StudentProfile.objects.create(
            first_name='Rafiq', last_name='NoSubj', mobile='+8801744444444', email='d@example.com',
            ssc_gpa=Decimal('4.60'), ssc_passing_year=2017, hsc_gpa=Decimal('4.50'), hsc_passing_year=2019,
            bachelor_cgpa=Decimal('3.30'), bachelor_passing_year=2024,
            bachelor_subject_raw='',
            ielts_overall=Decimal('6.5'),
        )
        ev_d = evaluate_course_eligibility(prof_d, self.msc_cs)
        self.assertEqual(ev_d['overall_status'], EligibilityResult.STATUS_PROFILE_INCOMPLETE)
        self.assertEqual(ev_d['subject_category_label'], 'Academic Match — Subject Not Provided')

        # Test E: HSC-only (no Bachelor's CGPA/Year) -> Bachelor's programs only
        self.client.post(
            reverse('core:save_profile'),
            data=self._base_profile_payload(bachelor_cgpa='', bachelor_passing_year='', bachelor_subject_raw=''),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        uni_list = self.client.get(reverse('core:university_detail_api', kwargs={'slug': self.manchester.slug}))
        self.assertEqual(uni_list.status_code, 200)
        degrees = {c['degree_level'] for c in uni_list.json()['university']['courses']}
        self.assertEqual(degrees, {Course.DEGREE_BACHELORS})

        # Test F: Bachelor's CGPA + EEE + English empty -> Profile Incomplete, no confirmed admission claim
        prof_f = StudentProfile.objects.create(
            first_name='Mehedi', last_name='EEE', mobile='+8801755555555', email='f@example.com',
            ssc_gpa=Decimal('4.80'), ssc_passing_year=2017, hsc_gpa=Decimal('4.80'), hsc_passing_year=2019,
            bachelor_cgpa=Decimal('3.50'), bachelor_passing_year=2024,
            bachelor_subject_raw='EEE', bachelor_subject_normalized='Electrical and Electronic Engineering',
        )
        ev_f = evaluate_course_eligibility(prof_f, self.msc_eee)
        self.assertEqual(ev_f['overall_status'], EligibilityResult.STATUS_PROFILE_INCOMPLETE)
        self.assertEqual(ev_f['subject_category_label'], 'Strong Academic Match')
        self.assertIn('missing required details', ev_f['summary'])

        # Test G: Unverified ambiguous vs explicit conversion course
        ev_ambig = evaluate_course_eligibility(prof_b, self.msc_ambig)
        ev_conv = evaluate_course_eligibility(prof_b, self.msc_conv)
        self.assertEqual(ev_ambig['subject_category_label'], 'Requirements Need Verification')
        self.assertEqual(ev_conv['overall_status'], EligibilityResult.STATUS_POTENTIALLY_ELIGIBLE)
        self.assertEqual(ev_conv['subject_category_label'], 'Related Subject Match')
        self.assertNotIn('Guaranteed', ev_conv['status_label'])

    def test_extractor_populates_subject_rules_and_field_provenance(self):
        from .course_discovery import enrich_university_course_details
        from .course_discovery import FetchResult

        sample_html = '''
        <html><body>
          <h1>MSc Artificial Intelligence</h1>
          <p>Entry requirements: Upper second-class (2:1) honours degree in Computer Science, Software Engineering, or a related discipline.</p>
          <p>International tuition fee (per annum): £38,500</p>
          <p>IELTS overall 7.0 with 6.5 in all components.</p>
          <p>Duration: 12 months full-time. Entry in September 2027.</p>
        </body></html>
        '''
        course = Course.objects.create(
            university=self.manchester,
            name='MSc Artificial Intelligence Provenance Test',
            degree_level=Course.DEGREE_MASTERS,
            official_source_url='https://www.manchester.ac.uk/study/masters/msc-ai-test/',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        audit = enrich_university_course_details(
            self.manchester,
            max_courses=20,
            request_delay=0.0,
            fetcher=lambda u: FetchResult(url=u, status=200, body=sample_html),
        )
        self.assertGreaterEqual(audit['courses_extracted'], 1)
        req = AcademicRequirement.objects.filter(course=course).first()
        self.assertIsNotNone(req)
        self.assertTrue(
            'Computer Science' in (req.accepted_disciplines or [])
            or 'Software Engineering' in (req.accepted_disciplines or [])
        )
        self.assertGreaterEqual(FieldProvenance.objects.filter(course=course).count(), 2)

    def test_multiline_ielts_and_nav_boilerplate_avoidance(self):
        text = (
            "Full entry requirementsHow to apply Book an open day Meet us join us\n"
            "Entry requirements\n"
            "Academic entry qualification overview\n"
            "Applicants normally hold a 2:1 honours degree in Computer Science, with taught in English note ignored.\n"
            "IELTS\n: overall score of 7.0 with no subskill below 6.5.\n"
            "Pearson PTE\n: at least 76 overall with no subskill below 70.\n"
        )
        st = AiAssistedExtractor.extract_structured_fields(
            text,
            'https://www.manchester.ac.uk/study/masters/courses/list/21573/msc-advanced-computer-science/',
            degree_level='masters',
        )
        eng_types = {e['test_type']: e['minimum_overall_score'] for e in st.get('english', [])}
        self.assertEqual(eng_types.get('IELTS'), Decimal('7.0'))
        self.assertEqual(eng_types.get('PTE'), Decimal('76'))
        acad = st.get('academic') or {}
        self.assertIn('Computer Science', acad.get('accepted_disciplines', []))
        self.assertNotIn('English', acad.get('accepted_disciplines', []))

    def test_crawl_queue_task_and_admin_monitoring_metrics(self):
        from unittest.mock import patch
        from django.contrib.auth import get_user_model
        from .models import CrawlQueueTask

        task = CrawlQueueTask.objects.create(
            country=self.uk,
            university=self.manchester,
            task_type=CrawlQueueTask.TYPE_DETAIL,
            status=CrawlQueueTask.STATUS_FAILED,
            attempts=1,
            max_attempts=3,
        )
        self.assertEqual(task.status, CrawlQueueTask.STATUS_FAILED)
        with patch(
            'core.management.commands.enrich_catalog_batch.enrich_university_course_details',
            return_value={'courses_extracted': 2, 'courses_saved_or_updated': 2},
        ):
            call_command('enrich_catalog_batch', '--country', 'United Kingdom', '--retry-failed', '--max-tasks', '1')
        task.refresh_from_db()
        self.assertEqual(task.status, CrawlQueueTask.STATUS_COMPLETED)

        staff = get_user_model().objects.create_user(
            username='staff_monitor', password='StrongPassword123!', is_staff=True
        )
        self.client.force_login(staff)
        cov_resp = self.client.get(reverse('core:api_admin_discovery_coverage'))
        self.assertEqual(cov_resp.status_code, 200)
        payload = cov_resp.json()
        for key in ('subject_taxonomy_count', 'courses_with_academic_rules_count', 'provenance_records_count', 'pending_queue_tasks', 'data_quality_percent'):
            self.assertIn(key, payload)


class StrictEligibilityFilteringAndDeduplicationTests(TestCase):
    """Comprehensive tests covering Scenarios 01-17 across all 6 destinations and deduplication."""

    @classmethod
    def setUpTestData(cls):
        from .services.subject_taxonomy import ensure_subject_taxonomy

        ensure_subject_taxonomy()
        cls.countries = {}
        for idx, (slug, name, short) in enumerate([
            ('australia', 'Australia', 'Australia'),
            ('united-kingdom', 'United Kingdom', 'UK'),
            ('canada', 'Canada', 'Canada'),
            ('new-zealand', 'New Zealand', 'New Zealand'),
            ('malaysia', 'Malaysia', 'Malaysia'),
            ('south-korea', 'South Korea', 'South Korea'),
        ], start=1):
            cls.countries[slug], _ = Country.objects.get_or_create(
                slug=slug,
                defaults={'name': name, 'display_name': short, 'display_order': idx, 'is_active': True},
            )

        cls.manitoba = University.objects.create(
            country=cls.countries['canada'],
            name='University of Manitoba Test',
            slug='manitoba-filter-test',
            qs_ranking=620,
            official_website='https://umanitoba.ca',
            official_domain='umanitoba.ca',
            recognition_status=University.RECOGNITION_RECOGNIZED,
            is_active=True,
            is_demo=False,
        )
        cls.excluded_uni = University.objects.create(
            country=cls.countries['canada'],
            name='Ineligible Only College',
            slug='ineligible-only-college',
            official_website='https://ineligible.example.ca',
            official_domain='ineligible.example.ca',
            recognition_status=University.RECOGNITION_RECOGNIZED,
            is_active=True,
            is_demo=False,
        )

        # Create one Master's course in each of the other 5 destinations for Test 16
        cls.country_unis = {}
        for slug in ('australia', 'united-kingdom', 'new-zealand', 'malaysia', 'south-korea'):
            u = University.objects.create(
                country=cls.countries[slug],
                name=f'Flagship {slug.title()} University',
                slug=f'flagship-{slug}-test',
                official_website=f'https://{slug}.example.edu',
                official_domain=f'{slug}.example.edu',
                is_active=True,
                is_demo=False,
            )
            Course.objects.create(
                university=u,
                name='MSc Computer Science',
                degree_level=Course.DEGREE_MASTERS,
                min_bachelor_cgpa=Decimal('3.00'),
                min_ielts_overall=Decimal('6.5'),
                min_pte_overall=58,
                academic_background_requirements='Bachelor degree in Computer Science or CSE',
                official_source_url=f'https://{slug}.example.edu/msc-cs',
                is_approved=True,
                is_active=True,
                is_demo=False,
            )
            Course.objects.create(
                university=u,
                name='BSc Computer Science',
                degree_level=Course.DEGREE_BACHELORS,
                min_hsc_gpa=Decimal('4.00'),
                min_ielts_overall=Decimal('6.0'),
                official_source_url=f'https://{slug}.example.edu/bsc-cs',
                is_approved=True,
                is_active=True,
                is_demo=False,
            )
            cls.country_unis[slug] = u

        # University with strictly ineligible course for Test 13
        cls.inelig_c = Course.objects.create(
            university=cls.excluded_uni,
            name='MSc Structural Engineering',
            degree_level=Course.DEGREE_MASTERS,
            min_bachelor_cgpa=Decimal('3.95'),
            min_ielts_overall=Decimal('8.5'),
            academic_background_requirements='Honours degree in Civil Engineering',
            official_source_url='https://ineligible.example.ca/civil',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        AcademicRequirement.objects.create(
            course=cls.inelig_c,
            applicant_country='International',
            qualification_level=Course.DEGREE_MASTERS,
            accepted_disciplines=['Civil Engineering'],
        )

        # Manitoba mixed courses + duplicates (Tests 10, 11, 12, 14)
        cls.rel_ma = Course.objects.create(
            university=cls.manitoba,
            name='Religion (MA)',
            degree_level=Course.DEGREE_MASTERS,
            official_source_url='https://umanitoba.ca/programs/religion-ma',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        # Title variation & same URL duplicate -> suppressed defensively & via merge
        cls.rel_dup_1 = Course.objects.create(
            university=cls.manitoba,
            name='MA Religion',
            degree_level=Course.DEGREE_MASTERS,
            official_source_url='https://umanitoba.ca/programs/religion-ma?utm_source=menu',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        cls.rel_dup_2 = Course.objects.create(
            university=cls.manitoba,
            name='Master of Arts in Religion',
            degree_level=Course.DEGREE_MASTERS,
            official_source_url='https://umanitoba.ca/programs/religion-ma',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        # Genuinely distinct degree type -> MUST remain separate!
        cls.rel_msc = Course.objects.create(
            university=cls.manitoba,
            name='MSc Religion',
            degree_level=Course.DEGREE_MASTERS,
            official_source_url='https://umanitoba.ca/programs/religion-msc',
            is_approved=True,
            is_active=True,
            is_demo=False,
        )

        # Distinct similar programs
        cls.mpa = Course.objects.create(
            university=cls.manitoba,
            name='Master of Public Administration',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language=Course.TEACHING_LANG_ENGLISH,
            min_bachelor_cgpa=Decimal('3.00'),
            min_ielts_overall=Decimal('6.5'),
            academic_background_requirements='Honours degree in Public Administration or Political Science',
            official_source_url='https://umanitoba.ca/programs/mpa',
            verification_date=date(2026, 6, 1),
            is_verified=True,
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        AcademicRequirement.objects.create(
            course=cls.mpa,
            applicant_country='International',
            qualification_level=Course.DEGREE_MASTERS,
            accepted_disciplines=['Public Administration', 'Political Science'],
        )
        cls.mpp = Course.objects.create(
            university=cls.manitoba,
            name='Master of Public Policy',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language=Course.TEACHING_LANG_ENGLISH,
            min_bachelor_cgpa=Decimal('3.00'),
            min_ielts_overall=Decimal('6.5'),
            academic_background_requirements='Honours degree in Public Administration or Economics',
            official_source_url='https://umanitoba.ca/programs/mpp',
            verification_date=date(2026, 6, 1),
            is_verified=True,
            is_approved=True,
            is_active=True,
            is_demo=False,
        )
        AcademicRequirement.objects.create(
            course=cls.mpp,
            applicant_country='International',
            qualification_level=Course.DEGREE_MASTERS,
            accepted_disciplines=['Public Administration', 'Economics'],
        )

    def _save(self, **overrides):
        payload = {
            'first_name': 'Nadia',
            'last_name': 'Tester',
            'mobile': '+8801712345678',
            'email': 'nadia.tester@example.com',
            'ssc_gpa': '4.80',
            'ssc_passing_year': '2018',
            'hsc_gpa': '4.70',
            'hsc_passing_year': '2020',
            'bachelor_cgpa': '3.50',
            'bachelor_passing_year': '2024',
            'bachelor_subject_raw': 'CSE',
            'ielts_overall': '7.0',
            'pte_overall': '',
        }
        payload.update(overrides)
        res = self.client.post(reverse('core:save_profile'), data=payload, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(res.status_code, 200)
        return res.json()

    def test_01_to_09_strict_filtering_language_and_degree_routing(self):
        # Test 08 / 01 / 02 / 04: Master's CSE + CGPA 3.50 + IELTS 7.0
        self._save(bachelor_cgpa='3.50', bachelor_passing_year='2024', bachelor_subject_raw='CSE', ielts_overall='7.0', pte_overall='')
        ca_unis = self.client.get(reverse('core:universities_api'), {'country': 'Canada'}).json()['results']
        ca_names = [u['name'] for u in ca_unis]
        # Test 13: University with 0 retained courses excluded
        self.assertNotIn('Ineligible Only College', ca_names)
        self.assertIn('University of Manitoba Test', ca_names)

        man_det = self.client.get(reverse('core:university_detail_api', kwargs={'slug': self.manitoba.slug})).json()['university']
        man_names = [c['name'] for c in man_det['courses']]
        # Test 02: Public Administration (MPA) & MPP have incompatible subject for CSE -> MUST be excluded!
        self.assertNotIn('Master of Public Administration', man_names)
        self.assertNotIn('Master of Public Policy', man_names)
        # Never show negative labels in retained courses
        for c in man_det['courses']:
            self.assertTrue(c['eligibility']['is_eligible_for_display'])
            self.assertIn(
                c['eligibility']['status_label'],
                (
                    'Verified Match',
                    'Potential Match',
                    'More Information Required',
                ),
            )

        # Test 05 & 07: Both IELTS (5.0 failing) & PTE (65 passing) -> no Wait, check Course w/ PTE 58 & IELTS 6.5!
        # Update to Political Science + IELTS 5.5 + PTE 62 -> IELTS fails 6.5, PTE satisfies 58 on country flagship
        self._save(bachelor_cgpa='3.50', bachelor_passing_year='2024', bachelor_subject_raw='CSE', ielts_overall='5.5', pte_overall='62')
        au_det = self.client.get(reverse('core:university_detail_api', kwargs={'slug': self.country_unis['australia'].slug})).json()['university']
        self.assertTrue(any(c['name'] == 'MSc Computer Science' for c in au_det['courses']))

        # Test 03 & 06: Optional Subject & Optional IELTS/PTE all blank -> retained safely!
        self._save(bachelor_cgpa='3.50', bachelor_passing_year='2024', bachelor_subject_raw='', ielts_overall='', pte_overall='')
        au_det2 = self.client.get(reverse('core:university_detail_api', kwargs={'slug': self.country_unis['australia'].slug})).json()['university']
        self.assertTrue(any(c['name'] == 'MSc Computer Science' for c in au_det2['courses']))

        # Test 09 & 15: Profile update back to HSC-only -> ONLY Bachelor's courses appear, Master's excluded
        self._save(bachelor_cgpa='', bachelor_passing_year='', bachelor_subject_raw='', ielts_overall='6.5', pte_overall='')
        au_bach = self.client.get(reverse('core:university_detail_api', kwargs={'slug': self.country_unis['australia'].slug})).json()['university']
        self.assertEqual([c['degree_level'] for c in au_bach['courses']], [Course.DEGREE_BACHELORS])

    def test_10_to_12_and_14_deduplication_and_mixed_sections(self):
        from .services.course_deduplication import audit_and_merge_duplicates

        # Ensure Religion (MA), MA Religion, Master of Arts in Religion collapse into ONE card,
        # while MSc Religion, MPA, and MPP stay distinct!
        self._save(bachelor_cgpa='3.50', bachelor_passing_year='2024', bachelor_subject_raw='Public Administration', ielts_overall='7.0')
        det_before_merge = self.client.get(reverse('core:university_detail_api', kwargs={'slug': self.manitoba.slug})).json()['university']
        names_before = [c['name'] for c in det_before_merge['courses']]
        religion_ma_like = [n for n in names_before if 'religion' in n.lower() and 'msc' not in n.lower()]
        self.assertEqual(len(religion_ma_like), 1)
        self.assertIn('MSc Religion', names_before)
        self.assertIn('Master of Public Administration', names_before)
        self.assertIn('Master of Public Policy', names_before)

        # Mixed sections check: matched (MPA & MPP) vs verification (Religion MA & MSc Religion)
        groups = {c['name']: c['eligibility']['result_group'] for c in det_before_merge['courses']}
        self.assertEqual(groups['Master of Public Administration'], 'matched')
        self.assertEqual(groups['Master of Public Policy'], 'matched')
        self.assertEqual(groups['MSc Religion'], 'verification')

        # Now run non-destructive DB merge and confirm rows stay preserved with canonical link
        merge_rep = audit_and_merge_duplicates(apply=True)
        self.assertGreaterEqual(merge_rep['duplicate_rows_merged'], 2)
        self.assertTrue(Course.objects.filter(pk=self.rel_dup_1.pk, is_duplicate_merged=True, canonical_course=self.rel_ma).exists())

    def test_16_all_six_destinations_consistent_filtering(self):
        self._save(bachelor_cgpa='3.50', bachelor_passing_year='2024', bachelor_subject_raw='CSE', ielts_overall='7.0')
        for slug, cname in [
            ('australia', 'Australia'),
            ('united-kingdom', 'United Kingdom'),
            ('canada', 'Canada'),
            ('new-zealand', 'New Zealand'),
            ('malaysia', 'Malaysia'),
            ('south-korea', 'South Korea'),
        ]:
            resp = self.client.get(reverse('core:universities_api'), {'country': cname})
            self.assertEqual(resp.status_code, 200)
            results = resp.json()['results']
            self.assertGreaterEqual(len(results), 1, f'Expected retained match in {cname}')
            for u in results:
                self.assertGreater(u['relevant_courses_count'], 0)
                self.assertNotIn(u['recommendation']['overall_status'], ('not_eligible',))


class PhaseUpgradeVerificationAndPerformanceTests(TestCase):
    """Acceptance tests for Phase A-I: Logos, QS 2027, Boilerplate Cleaner, Pagination, & Performance."""

    @classmethod
    def setUpTestData(cls):
        from .services.subject_taxonomy import ensure_subject_taxonomy

        ensure_subject_taxonomy()
        cls.au, _ = Country.objects.get_or_create(
            slug='australia',
            defaults={'name': 'Australia', 'display_name': 'Australia', 'display_order': 1, 'is_active': True},
        )
        cls.uni = University.objects.create(
            country=cls.au,
            name='Deakin Test PoC University',
            slug='deakin-test-poc',
            official_website='https://www.deakin.edu.au/',
            official_domain='deakin.edu.au',
            qs_ranking=227,
            qs_ranking_year=2027,
            ranking_status=University.RANKING_RANKED,
            logo_status=University.LOGO_MISSING,
            is_active=True,
            is_demo=False,
        )
        cls.unranked_uni = University.objects.create(
            country=cls.au,
            name='Unranked Regional Test University',
            slug='unranked-regional-test',
            official_website='https://regional.edu.au/',
            official_domain='regional.edu.au',
            logo_status=University.LOGO_MISSING,
            is_active=True,
            is_demo=False,
        )
        for idx in range(25):
            Course.objects.create(
                university=cls.uni,
                name=f'Master of Computer Science Track {idx + 1}',
                program_code=f'MCS{idx + 100}',
                degree_level=Course.DEGREE_MASTERS,
                min_bachelor_cgpa=Decimal('3.00'),
                min_ielts_overall=Decimal('6.5'),
                official_source_url=f'https://www.deakin.edu.au/courses/mcs-{idx + 1}',
                is_approved=True,
                is_active=True,
                is_demo=False,
            )

    def test_slim_home_recommendations_summary_and_course_search_pagination(self):
        # 1. Homepage must NOT dump the bulk course array into HTML
        home_res = self.client.get(reverse('core:home'))
        self.assertEqual(home_res.status_code, 200)
        html = home_res.content.decode('utf-8')
        self.assertIn('id="study-catalog-data"', html)
        self.assertNotIn('Master of Computer Science Track 25', html)

        # 2. Save profile in slim=1 mode
        save_res = self.client.post(
            reverse('core:save_profile') + '?slim=1',
            data={
                'first_name': 'Tariq',
                'last_name': 'Hasan',
                'mobile': '+8801711112222',
                'email': 'tariq.perf@example.com',
                'ssc_gpa': '4.80',
                'ssc_passing_year': '2018',
                'hsc_gpa': '4.70',
                'hsc_passing_year': '2020',
                'bachelor_cgpa': '3.50',
                'bachelor_passing_year': '2024',
                'bachelor_subject_raw': 'CSE',
                'ielts_overall': '7.0',
                'pte_overall': '',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(save_res.status_code, 200)
        body = save_res.json()
        self.assertTrue(body['ok'])
        self.assertNotIn('catalog', body)

        # 3. Recommendations summary endpoint returns country counts accurately
        summary_res = self.client.get(reverse('core:recommendations_summary_api'))
        self.assertEqual(summary_res.status_code, 200)
        au_summary = next(c for c in summary_res.json()['countries'] if c['id'] == 'Australia')
        self.assertGreaterEqual(au_summary['total_courses'], 25)
        self.assertGreaterEqual(au_summary['universities_count'], 1)

        # 4. Screen 4 university_courses_api supports pagination, search & avoids course N+1 university/english/policy queries
        with self.assertNumQueries(8):
            page1 = self.client.get(
                reverse('core:university_courses_api', kwargs={'slug': self.uni.slug}),
                {'page': '1', 'page_size': '10'},
            )
        self.assertEqual(page1.status_code, 200)
        p1_data = page1.json()
        self.assertEqual(p1_data['total_count'], 25)
        self.assertEqual(p1_data['total_pages'], 3)
        self.assertEqual(len(p1_data['courses']), 10)
        self.assertTrue(p1_data['has_next'])

        search_res = self.client.get(
            reverse('core:university_courses_api', kwargs={'slug': self.uni.slug}),
            {'q': 'MCS124'},
        ).json()
        self.assertEqual(search_res['total_count'], 1)
        self.assertEqual(search_res['courses'][0]['program_code'], 'MCS124')

    def test_logo_magic_byte_validation_and_admin_report(self):
        from .services.university_discovery import OfficialDomainVerificationService

        ok_png, ext_png = OfficialDomainVerificationService.is_valid_image_bytes(
            b'\x89PNG\r\n\x1a\n' + b'0' * 100, 'image/png'
        )
        self.assertTrue(ok_png)
        self.assertEqual(ext_png, '.png')

        ok_svg, ext_svg = OfficialDomainVerificationService.is_valid_image_bytes(
            b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="10"/></svg>' + b' ' * 40, 'image/svg+xml'
        )
        self.assertTrue(ok_svg)
        self.assertEqual(ext_svg, '.svg')

        bad_svg, reason_svg = OfficialDomainVerificationService.is_valid_image_bytes(
            b'<svg><script>alert(1)</script></svg>' + b' ' * 40, 'image/svg+xml'
        )
        self.assertFalse(bad_svg)
        self.assertIn('script', reason_svg.lower())

        bad_html, _ = OfficialDomainVerificationService.is_valid_image_bytes(
            b'<!DOCTYPE html><html>404 Not Found</html>' + b' ' * 50, 'text/html'
        )
        self.assertFalse(bad_html)

        # Staff admin logo report page accessible only to staff
        anon_resp = self.client.get('/admin/core/university/logo-report/')
        self.assertEqual(anon_resp.status_code, 302)

        from django.contrib.auth import get_user_model
        staff_user = get_user_model().objects.create_superuser('logo_admin', 'logo@example.com', 'SafePass123!')
        self.client.force_login(staff_user)
        staff_resp = self.client.get('/admin/core/university/logo-report/')
        self.assertEqual(staff_resp.status_code, 200)
        self.assertContains(staff_resp, 'University Logo Verification Report')
        self.assertContains(staff_resp, 'Deakin Test PoC University')

    def test_qs_2027_import_preserves_bands_ties_and_unranked(self):
        from .qs_rankings import import_verified_qs_records
        from .models import UniversityRanking

        res = import_verified_qs_records(
            [
                {
                    'name': 'Deakin Test PoC University',
                    'country': 'Australia',
                    'official_domain': 'deakin.edu.au',
                    'rank_display': '201-250',
                    'qs_source_url': 'https://www.topuniversities.com/universities/deakin-university',
                },
                {
                    'name': 'Unranked Regional Test University',
                    'country': 'Australia',
                    'official_domain': 'regional.edu.au',
                    'rank_display': 'Unranked',
                    'ranking_status': University.RANKING_NOT_RANKED,
                },
            ],
            edition_year=2027,
        )
        self.assertEqual(res['updated'], 1)
        self.assertEqual(res['unranked_marked'], 1)
        self.uni.refresh_from_db()
        self.unranked_uni.refresh_from_db()
        self.assertEqual(self.uni.qs_ranking, 201)
        self.assertEqual(self.uni.qs_rank_display, '201-250')
        self.assertEqual(self.uni.qs_ranking_year, 2027)
        self.assertIsNone(self.unranked_uni.qs_ranking)
        self.assertEqual(self.unranked_uni.ranking_status, University.RANKING_NOT_RANKED)
        self.assertTrue(
            UniversityRanking.objects.filter(university=self.uni, ranking_edition='2027', rank_display_value='201-250').exists()
        )

    def test_boilerplate_stripper_cleans_navigation_noise(self):
        from .course_discovery import strip_scraped_boilerplate

        noisy = 'Skip to main content Toggle navigation AUD 10,000 International Merit Scholarship for high achievers. Privacy policy Accept cookies'
        cleaned = strip_scraped_boilerplate(noisy)
        self.assertNotIn('Skip to main content', cleaned)
        self.assertNotIn('Privacy policy', cleaned)
        self.assertIn('AUD 10,000 International Merit Scholarship for high achievers.', cleaned)

        crumb = 'Home > Study > Fees > Scholarships > Undergraduate'
        self.assertEqual(strip_scraped_boilerplate(crumb), '')


class Phase1CriticalDataQualityAndMatchingTests(TestCase):
    """Comprehensive regression suite covering Phase 1 Tasks 1-9 (11 focused test methods)."""

    def setUp(self):
        self.au, _ = Country.objects.get_or_create(slug='australia', defaults={'name': 'Australia'})
        self.my, _ = Country.objects.get_or_create(slug='malaysia', defaults={'name': 'Malaysia'})
        self.uk, _ = Country.objects.get_or_create(slug='united-kingdom', defaults={'name': 'United Kingdom'})

        self.jcu, _ = University.objects.get_or_create(
            country=self.au,
            name='James Cook University',
            defaults={
                'official_website': 'https://www.jcu.edu.au',
                'recognition_status': University.RECOGNITION_RECOGNIZED,
            },
        )
        self.um, _ = University.objects.get_or_create(
            country=self.my,
            name='Universiti Malaya',
            defaults={
                'official_website': 'https://www.um.edu.my',
                'recognition_status': University.RECOGNITION_RECOGNIZED,
            },
        )
        self.man, _ = University.objects.get_or_create(
            country=self.uk,
            name='The University of Manchester',
            defaults={
                'official_website': 'https://www.manchester.ac.uk',
                'recognition_status': University.RECOGNITION_RECOGNIZED,
            },
        )

    def test_01_invalid_non_program_page_rejected_and_quarantined(self):
        from .course_discovery import quarantine_invalid_courses, validate_academic_program

        ok, reason = validate_academic_program(
            'Campus Master Plans',
            source_url='https://www.jcu.edu.au/estate/campus-master-plans',
        )
        self.assertFalse(ok)
        self.assertTrue(bool(reason))

        # Valid medical lab degree must pass validation
        ok_med, _ = validate_academic_program(
            'Bachelor of Medical Laboratory Science (Honours)',
            source_url='https://www.jcu.edu.au/courses/bachelor-of-medical-laboratory-science-honours',
        )
        self.assertTrue(ok_med)

        bad_course = Course.objects.create(
            university=self.jcu,
            name='Campus Master Plans',
            degree_level=Course.DEGREE_MASTERS,
            official_source_url='https://www.jcu.edu.au/estate/campus-master-plans',
            is_approved=True,
            is_active=True,
        )
        good_course = Course.objects.create(
            university=self.jcu,
            name='Master of Information Technology',
            degree_level=Course.DEGREE_MASTERS,
            official_source_url='https://www.jcu.edu.au/courses/master-of-information-technology',
            is_approved=True,
            is_active=True,
        )
        report = quarantine_invalid_courses(apply=True)
        self.assertGreaterEqual(report['flagged_count'], 1)
        bad_course.refresh_from_db()
        good_course.refresh_from_db()
        self.assertFalse(bad_course.is_approved)
        self.assertTrue(good_course.is_approved)
        self.assertTrue(
            CourseSyncDraft.objects.filter(
                target_course=bad_course,
                status=CourseSyncDraft.STATUS_PENDING,
            ).exists()
        )

    def test_02_duplicate_programs_shared_canonical_url_and_distinct_titles(self):
        from .services.course_deduplication import audit_and_merge_duplicates

        c1 = Course.objects.create(
            university=self.um,
            name='Bachelor of Computer Science (Artificial Intelligence)',
            degree_level=Course.DEGREE_BACHELORS,
            official_source_url='https://study.um.edu.my/bachelor-of-computer-science-artificial-intelligence',
            min_gpa_cgpa=Decimal('3.00'),
            grading_scale='HSC GPA 5.00',
            verification_date=date(2026, 5, 1),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        c2 = Course.objects.create(
            university=self.um,
            name='Bachelor of Computer Science (AI)',
            degree_level=Course.DEGREE_BACHELORS,
            official_source_url='https://study.um.edu.my/bachelor-of-computer-science-artificial-intelligence',
            is_approved=True,
            is_active=True,
        )
        c_distinct = Course.objects.create(
            university=self.um,
            name='Bachelor of Computer Science (Software Engineering)',
            degree_level=Course.DEGREE_BACHELORS,
            official_source_url='https://study.um.edu.my/bachelor-of-computer-science-software-engineering',
            is_approved=True,
            is_active=True,
        )
        report = audit_and_merge_duplicates(apply=True)
        self.assertGreaterEqual(report['duplicate_rows_merged'], 1)
        c1.refresh_from_db()
        c2.refresh_from_db()
        c_distinct.refresh_from_db()
        self.assertTrue(c1.is_active)
        self.assertFalse(c2.is_active)
        self.assertTrue(c_distinct.is_active)

    def test_03_scholarship_extraction_noise_cleanup(self):
        from .course_discovery import cleanup_noisy_scholarships, is_clean_scholarship_text

        self.assertFalse(
            is_clean_scholarship_text(
                'Welcome to Universiti Malaya UM121 About UM121 Top 2% Scientist Skip to main content Toggle navigation'
            )
        )
        self.assertTrue(
            is_clean_scholarship_text(
                'AUD 10,000 International Excellence Scholarship awarded for academic merit up to 25% tuition reduction.'
            )
        )

        noisy_schol = Scholarship.objects.create(
            university=self.um,
            name='Navigation Menu Scholarship',
            eligibility_criteria='Welcome to Universiti Malaya UM121 About UM121 Skip to main content Toggle navigation',
            is_active=True,
        )
        valid_schol = Scholarship.objects.create(
            university=self.um,
            name='UM Merit Tuition Grant',
            eligibility_criteria='Covers up to 25% tuition fee waiver for eligible international students.',
            is_active=True,
        )
        res = cleanup_noisy_scholarships(apply=True)
        self.assertEqual(res['deactivated_scholarships'], 1)
        noisy_schol.refresh_from_db()
        valid_schol.refresh_from_db()
        self.assertFalse(noisy_schol.is_active)
        self.assertTrue(valid_schol.is_active)

    def test_04_verified_criteria_requires_verified_source_and_date(self):
        course = Course.objects.create(
            university=self.um,
            name='Bachelor of Science in Computing',
            degree_level=Course.DEGREE_BACHELORS,
            teaching_language=Course.TEACHING_LANG_ENGLISH,
            min_gpa_cgpa=Decimal('4.00'),
            grading_scale='HSC GPA 5.00',
            min_ielts_overall=Decimal('6.0'),
            official_source_url='',
            verification_date=None,
            is_verified=False,
            is_approved=True,
            is_active=True,
        )
        profile = StudentProfile.objects.create(
            first_name='Ariyan', last_name='Khan', mobile='+8801711111111', email='ariyan@example.com',
            ssc_gpa=Decimal('4.80'), ssc_passing_year=2022, hsc_gpa=Decimal('4.70'), hsc_passing_year=2024,
            ielts_overall=Decimal('6.5'),
        )
        ev = evaluate_course_eligibility(profile, course)
        self.assertNotEqual(ev['overall_status'], EligibilityResult.STATUS_ELIGIBLE)
        self.assertEqual(ev['overall_status'], EligibilityResult.STATUS_INSUFFICIENT_INFO)
        self.assertEqual(ev['checks']['source_verification'], 'UNKNOWN')

        course.official_source_url = 'https://study.um.edu.my/computing'
        course.verification_date = date(2026, 6, 1)
        course.is_verified = True
        course.save()
        ev2 = evaluate_course_eligibility(profile, course)
        self.assertEqual(ev2['overall_status'], EligibilityResult.STATUS_ELIGIBLE)
        self.assertEqual(ev2['status_label'], 'Verified Match')

    def test_05_non_bd_or_blank_scale_never_treated_as_hsc_gpa(self):
        stpm_course = Course.objects.create(
            university=self.um,
            name='Bachelor of Computer Science (Data Science)',
            degree_level=Course.DEGREE_BACHELORS,
            min_gpa_cgpa=Decimal('3.00'),
            grading_scale='',
            academic_background_requirements='STPM CGPA 3.00 with Mathematics',
            min_ielts_overall=Decimal('6.0'),
            official_source_url='https://study.um.edu.my/data-science',
            verification_date=date(2026, 6, 1),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        profile = StudentProfile.objects.create(
            first_name='Nadia', last_name='Rahman', mobile='+8801722222222', email='nadia@example.com',
            ssc_gpa=Decimal('4.60'), ssc_passing_year=2022, hsc_gpa=Decimal('4.50'), hsc_passing_year=2024,
            ielts_overall=Decimal('6.5'),
        )
        ev = evaluate_course_eligibility(profile, stpm_course)
        self.assertNotEqual(ev['overall_status'], EligibilityResult.STATUS_ELIGIBLE)
        self.assertEqual(ev['checks']['academic'], 'UNKNOWN')

    def test_06_mathematics_prerequisite_unknown_blocks_verified_status(self):
        course = Course.objects.create(
            university=self.um,
            name='Bachelor of Computer Science (Artificial Intelligence)',
            degree_level=Course.DEGREE_BACHELORS,
            min_gpa_cgpa=Decimal('4.00'),
            grading_scale='HSC GPA 5.00',
            min_ielts_overall=Decimal('6.0'),
            academic_background_requirements='HSC GPA 4.00 with Higher Mathematics',
            official_source_url='https://study.um.edu.my/cs-ai',
            verification_date=date(2026, 6, 1),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        profile = StudentProfile.objects.create(
            first_name='Tasnim', last_name='Akter', mobile='+8801733333333', email='tasnim@example.com',
            ssc_gpa=Decimal('4.50'), ssc_passing_year=2022, hsc_gpa=Decimal('4.50'), hsc_passing_year=2024,
            ielts_overall=Decimal('6.5'),
        )
        ev = evaluate_course_eligibility(profile, course)
        self.assertEqual(ev['checks']['prerequisites'], 'UNKNOWN')
        self.assertEqual(ev['overall_status'], EligibilityResult.STATUS_PROFILE_INCOMPLETE)
        self.assertEqual(ev['status_label'], 'More Information Required')

    def test_07_low_hsc_gpa_classified_improvement_required_and_excluded(self):
        course = Course.objects.create(
            university=self.jcu,
            name='Bachelor of Engineering (Honours)',
            degree_level=Course.DEGREE_BACHELORS,
            min_gpa_cgpa=Decimal('4.50'),
            grading_scale='HSC GPA 5.00',
            min_ielts_overall=Decimal('6.5'),
            official_source_url='https://www.jcu.edu.au/courses/beng',
            verification_date=date(2026, 6, 1),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        profile = StudentProfile.objects.create(
            first_name='Sajib', last_name='Hasan', mobile='+8801744444444', email='sajib@example.com',
            ssc_gpa=Decimal('4.50'), ssc_passing_year=2022, hsc_gpa=Decimal('4.00'), hsc_passing_year=2024,
            ielts_overall=Decimal('6.5'),
        )
        ev = evaluate_course_eligibility(profile, course)
        self.assertEqual(ev['checks']['academic'], 'FAIL')
        self.assertEqual(ev['overall_status'], EligibilityResult.STATUS_IMPROVEMENT_REQUIRED)
        self.assertFalse(ev['is_eligible_for_display'])

    def test_08_ielts_and_pte_alternatives_and_band_check(self):
        course = Course.objects.create(
            university=self.man,
            name='Master of Data Science',
            degree_level=Course.DEGREE_MASTERS,
            min_gpa_cgpa=Decimal('3.20'),
            grading_scale='CGPA 4.00',
            academic_background_requirements='Honours degree in any quantitative discipline',
            min_ielts_overall=Decimal('6.5'),
            min_ielts_writing=Decimal('6.0'),
            min_pte_overall=62,
            official_source_url='https://www.manchester.ac.uk/msc-ds',
            verification_date=date(2026, 6, 1),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        AcademicRequirement.objects.create(
            course=course,
            applicant_country='International',
            qualification_level=Course.DEGREE_MASTERS,
            any_discipline=True,
        )
        profile = StudentProfile.objects.create(
            first_name='Rafi', last_name='Islam', mobile='+8801755555555', email='rafi@example.com',
            ssc_gpa=Decimal('4.80'), ssc_passing_year=2017, hsc_gpa=Decimal('4.80'), hsc_passing_year=2019,
            bachelor_cgpa=Decimal('3.50'), bachelor_passing_year=2024,
            ielts_overall=Decimal('7.0'),
            pte_overall=64,
        )
        # PTE satisfies alternative language route even without IELTS component breakdown
        ev_pte_only = evaluate_course_eligibility(profile, course)
        self.assertTrue(ev_pte_only['is_eligible_for_display'])

        # If only IELTS provided and writing band is 5.5 < 6.0 -> FAIL / NOT_ELIGIBLE (band fail)
        profile.pte_overall = None
        profile.save()
        ev_low_band = evaluate_course_eligibility(profile, course, student_english_bands={'writing': Decimal('5.5')})
        self.assertEqual(ev_low_band['checks']['english'], 'FAIL')
        self.assertEqual(ev_low_band['overall_status'], EligibilityResult.STATUS_NOT_ELIGIBLE)

    def test_09_university_wide_english_policy_fallback_and_separated_counts(self):
        EnglishRequirement.objects.create(
            university=self.jcu,
            test_type='IELTS',
            minimum_overall_score=Decimal('6.5'),
            requirement_scope='masters',
            official_source_url='https://www.jcu.edu.au/english-requirements',
            verification_status='VERIFIED',
        )
        c_ok = Course.objects.create(
            university=self.jcu,
            name='Master of Public Health',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language=Course.TEACHING_LANG_ENGLISH,
            min_gpa_cgpa=Decimal('2.80'),
            grading_scale='CGPA 4.00',
            academic_background_requirements='Bachelor degree in Public Health or related field',
            english_requirements_source_url='https://www.jcu.edu.au/english-requirements',
            official_source_url='https://www.jcu.edu.au/courses/mph',
            verification_date=date(2026, 6, 1),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        AcademicRequirement.objects.create(
            course=c_ok,
            applicant_country='International',
            qualification_level=Course.DEGREE_MASTERS,
            accepted_disciplines=['Public Health'],
        )
        c_unverified = Course.objects.create(
            university=self.jcu,
            name='Master of Global Development',
            degree_level=Course.DEGREE_MASTERS,
            official_source_url='',
            is_verified=False,
            is_approved=True,
            is_active=True,
        )
        c_fail = Course.objects.create(
            university=self.jcu,
            name='Master of Philosophy',
            degree_level=Course.DEGREE_MASTERS,
            min_gpa_cgpa=Decimal('3.80'),
            grading_scale='CGPA 4.00',
            official_source_url='https://www.jcu.edu.au/courses/mphil',
            verification_date=date(2026, 6, 1),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        profile = StudentProfile.objects.create(
            first_name='Tariq', last_name='Aziz', mobile='+8801766666666', email='tariq@example.com',
            ssc_gpa=Decimal('4.50'), ssc_passing_year=2017, hsc_gpa=Decimal('4.50'), hsc_passing_year=2019,
            bachelor_cgpa=Decimal('3.20'), bachelor_passing_year=2024,
            bachelor_subject_raw='Public Health', bachelor_subject_normalized='Public Health',
            ielts_overall=Decimal('6.5'),
        )
        rec = evaluate_university_recommendation(profile, self.jcu, [c_ok, c_unverified, c_fail])
        self.assertEqual(rec['total_available_count'], 3)
        self.assertEqual(rec['verified_matches_count'], 1)
        self.assertEqual(rec['insufficient_info_count'], 1)
        self.assertEqual(rec['requirements_not_met_count'], 1)
        self.assertEqual(rec['matched_courses_count'], 1)

    def test_10_hsc_vs_bachelor_degree_routing(self):
        b_course = Course.objects.create(
            university=self.au if False else self.jcu,
            name='Bachelor of Information Technology',
            degree_level=Course.DEGREE_BACHELORS,
            is_approved=True,
            is_active=True,
        )
        m_course = Course.objects.create(
            university=self.jcu,
            name='Master of Information Technology',
            degree_level=Course.DEGREE_MASTERS,
            is_approved=True,
            is_active=True,
        )
        hsc_profile = StudentProfile.objects.create(
            first_name='Labib', last_name='Hossain', mobile='+8801777777777', email='labib@example.com',
            ssc_gpa=Decimal('4.50'), ssc_passing_year=2022, hsc_gpa=Decimal('4.50'), hsc_passing_year=2024,
        )
        ev_m = evaluate_course_eligibility(hsc_profile, m_course)
        self.assertEqual(ev_m['overall_status'], EligibilityResult.STATUS_NOT_ELIGIBLE)
        ev_b = evaluate_course_eligibility(hsc_profile, b_course)
        self.assertTrue(ev_b['is_eligible_for_display'])

    def test_11_rejects_zero_only_and_invalid_mobile_numbers(self):
        res = self.client.post(
            reverse('core:save_profile'),
            data={
                'first_name': 'Bad',
                'last_name': 'Phone',
                'mobile': '0000000000',
                'email': 'badphone@example.com',
                'ssc_gpa': '4.50',
                'ssc_passing_year': '2022',
                'hsc_gpa': '4.50',
                'hsc_passing_year': '2024',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn('mobile', res.json()['errors'])

        with self.assertRaises(ValidationError):
            StudentProfile(
                first_name='Zero', last_name='Phone', mobile='000-000-0000', email='z@example.com',
                ssc_gpa=Decimal('4.50'), ssc_passing_year=2022, hsc_gpa=Decimal('4.50'), hsc_passing_year=2024,
            ).full_clean()


class Phase2UpgradeRegressionTests(TestCase):
    """Regression suite covering Phase 2 Steps 1-8 fixes."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.au, _ = Country.objects.get_or_create(slug='australia', defaults={'name': 'Australia'})
        self.uk, _ = Country.objects.get_or_create(slug='united-kingdom', defaults={'name': 'United Kingdom'})

    def test_01_white_svg_logo_surface_detection(self):
        from .views import _resolve_logo_surface

        self.assertEqual(_resolve_logo_surface('/static/core/logos/james-cook-university.svg'), 'dark')
        self.assertEqual(_resolve_logo_surface('/static/core/logos/university-of-glasgow.svg'), 'dark')
        self.assertEqual(_resolve_logo_surface('/static/core/logos/murdoch-university.svg'), 'light')
        self.assertEqual(_resolve_logo_surface(''), 'light')

    def test_02_faculty_department_noise_rejected_and_cleaned(self):
        from .course_discovery import (
            cleanup_noisy_faculty_departments,
            extract_course_from_html,
            is_valid_faculty_department,
        )

        self.assertFalse(is_valid_faculty_department('Fees and Scholarships'))
        self.assertFalse(
            is_valid_faculty_department(
                "You can't apply to this course until you're at Cambridge."
            )
        )
        self.assertTrue(is_valid_faculty_department('College of Science and Engineering'))

        noisy_html = '''
        <html><body>
          <h1>Bachelor of Science</h1>
          <p>Faculty: Fees and Scholarships</p>
          <p>Duration: 3 years full-time</p>
        </body></html>
        '''
        extracted, _, _ = extract_course_from_html(noisy_html, 'https://www.jcu.edu.au/courses/bsc')
        self.assertIsNotNone(extracted)
        self.assertEqual(extracted['faculty_department'], '')

        uni, _ = University.objects.get_or_create(
            country=self.au, name='Faculty Test Uni', defaults={'official_website': 'https://www.jcu.edu.au'}
        )
        bad_c = Course.objects.create(
            university=uni,
            name='Bachelor of Science',
            degree_level=Course.DEGREE_BACHELORS,
            faculty_department='Fees and Scholarships',
            is_approved=True,
            is_active=True,
        )
        good_c = Course.objects.create(
            university=uni,
            name='Bachelor of Arts',
            degree_level=Course.DEGREE_BACHELORS,
            faculty_department='College of Arts, Society and Education',
            is_approved=True,
            is_active=True,
        )
        res = cleanup_noisy_faculty_departments(apply=True)
        self.assertEqual(res['cleaned_faculty_departments'], 1)
        bad_c.refresh_from_db()
        good_c.refresh_from_db()
        self.assertEqual(bad_c.faculty_department, '')
        self.assertEqual(good_c.faculty_department, 'College of Arts, Society and Education')

    def test_03_excel_xlsx_bulk_import_and_lock_protection(self):
        import io
        import zipfile
        from .csv_import import decode_uploaded_csv

        uni, _ = University.objects.get_or_create(
            country=self.uk, name='Excel Import U', defaults={'official_website': 'https://excel-u.ac.uk'}
        )
        # Lock tuition_fee manually at university level before import
        FieldSyncPolicy.objects.create(
            university=uni, field_name='tuition_fee', policy=POLICY_LOCKED, notes='Admin verified manually'
        )
        existing = Course.objects.create(
            university=uni,
            name='Bachelor of Software Systems',
            program_code='BSS01',
            degree_level=Course.DEGREE_BACHELORS,
            tuition_fee=Decimal('22000.00'),
            currency='GBP',
            is_approved=True,
            is_active=True,
        )

        # Build valid minimal .xlsx workbook containing 2 rows (update locked course + add new course)
        content_types = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '</Types>'
        )
        rels = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'
        )
        workbook = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Courses" sheetId="1" r:id="rId1"/></sheets>'
            '</workbook>'
        )
        wb_rels = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '</Relationships>'
        )
        sheet1 = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1">'
            '<c r="A1" t="inlineStr"><is><t>course_name</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>program_code</t></is></c>'
            '<c r="C1" t="inlineStr"><is><t>degree_level</t></is></c>'
            '<c r="D1" t="inlineStr"><is><t>tuition_fee</t></is></c>'
            '<c r="E1" t="inlineStr"><is><t>currency</t></is></c>'
            '<c r="F1" t="inlineStr"><is><t>duration</t></is></c>'
            '</row>'
            '<row r="2">'
            '<c r="A2" t="inlineStr"><is><t>Bachelor of Software Systems</t></is></c>'
            '<c r="B2" t="inlineStr"><is><t>BSS01</t></is></c>'
            '<c r="C2" t="inlineStr"><is><t>bachelors</t></is></c>'
            '<c r="D2" t="inlineStr"><is><t>99999</t></is></c>'
            '<c r="E2" t="inlineStr"><is><t>GBP</t></is></c>'
            '<c r="F2" t="inlineStr"><is><t>3 years full-time</t></is></c>'
            '</row>'
            '<row r="3">'
            '<c r="A3" t="inlineStr"><is><t>Master of Artificial Intelligence</t></is></c>'
            '<c r="B3" t="inlineStr"><is><t>MAI02</t></is></c>'
            '<c r="C3" t="inlineStr"><is><t>masters</t></is></c>'
            '<c r="D3" t="inlineStr"><is><t>31000</t></is></c>'
            '<c r="E3" t="inlineStr"><is><t>GBP</t></is></c>'
            '<c r="F3" t="inlineStr"><is><t>1 year full-time</t></is></c>'
            '</row>'
            '</sheetData></worksheet>'
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('[Content_Types].xml', content_types)
            zf.writestr('_rels/.rels', rels)
            zf.writestr('xl/workbook.xml', workbook)
            zf.writestr('xl/_rels/workbook.xml.rels', wb_rels)
            zf.writestr('xl/worksheets/sheet1.xml', sheet1)

        upload = SimpleUploadedFile(
            'courses_import.xlsx',
            buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        csv_text = decode_uploaded_csv(upload)
        preview = validate_csv_import(csv_text, university=uni, import_mode='update_existing')
        self.assertTrue(preview['can_import'])
        self.assertEqual(preview['summary']['error_count'], 0)
        summary = execute_csv_import(csv_text, university=uni, import_mode='update_existing')
        self.assertEqual(summary['created_count'], 1)
        self.assertEqual(summary['updated_count'], 1)

        existing.refresh_from_db()
        # Locked tuition_fee MUST NOT be overwritten to 99999!
        self.assertEqual(existing.tuition_fee, Decimal('22000.00'))
        self.assertEqual(existing.duration, '3 years full-time')
        self.assertTrue(Course.objects.filter(university=uni, program_code='MAI02').exists())

    def test_04_step6_improvement_required_gap_math_and_five_labels(self):
        uni, _ = University.objects.get_or_create(
            country=self.au, name='Gap Math Uni', defaults={'official_website': 'https://gap-math.edu.au'}
        )
        course = Course.objects.create(
            university=uni,
            name='Bachelor of Nursing',
            degree_level=Course.DEGREE_BACHELORS,
            min_hsc_gpa=Decimal('4.50'),
            grading_scale='HSC GPA 5.00',
            min_ielts_overall=Decimal('6.5'),
            official_source_url='https://gap-math.edu.au/nursing',
            verification_date=date(2026, 6, 1),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        profile = StudentProfile.objects.create(
            first_name='Mina', last_name='Islam', mobile='+8801712340000', email='mina@example.com',
            ssc_gpa=Decimal('4.80'), ssc_passing_year=2022, hsc_gpa=Decimal('4.80'), hsc_passing_year=2024,
            ielts_overall=Decimal('6.0'),
        )
        ev = evaluate_course_eligibility(profile, course)
        self.assertEqual(ev['status_label'], 'Improvement Required')
        joined = ' '.join(ev['reasons'])
        self.assertIn('Required IELTS: 6.5', joined)
        self.assertIn('Your IELTS: 6.0', joined)
        self.assertIn('Improvement Required: 0.5', joined)

    def test_05_per_student_cache_isolation_and_audit_report(self):
        from .source_adapters import generate_full_database_quality_audit

        uni, _ = University.objects.get_or_create(
            country=self.au, name='Cache Iso Uni', defaults={'official_website': 'https://cache-iso.edu.au'}
        )
        Course.objects.create(
            university=uni,
            name='Bachelor of Commerce',
            degree_level=Course.DEGREE_BACHELORS,
            official_source_url='https://cache-iso.edu.au/bcom',
            verification_date=date(2026, 6, 1),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        Course.objects.create(
            university=uni,
            name='Master of Commerce',
            degree_level=Course.DEGREE_MASTERS,
            official_source_url='https://cache-iso.edu.au/mcom',
            verification_date=date(2026, 6, 1),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )

        # Student A: HSC-only (sees Bachelors only)
        client_a = Client()
        client_a.post(
            reverse('core:save_profile'),
            data={
                'first_name': 'StudentA', 'last_name': 'HSC', 'mobile': '+8801711111101',
                'email': 'a@iso.com', 'ssc_gpa': '4.80', 'ssc_passing_year': '2022',
                'hsc_gpa': '4.80', 'hsc_passing_year': '2024',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        # Student B: Master's profile (sees Masters only)
        client_b = Client()
        client_b.post(
            reverse('core:save_profile'),
            data={
                'first_name': 'StudentB', 'last_name': 'MSc', 'mobile': '+8801711111102',
                'email': 'b@iso.com', 'ssc_gpa': '4.80', 'ssc_passing_year': '2018',
                'hsc_gpa': '4.80', 'hsc_passing_year': '2020',
                'bachelor_cgpa': '3.50', 'bachelor_passing_year': '2024',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        sum_a = client_a.get(reverse('core:recommendations_summary_api')).json()
        sum_b = client_b.get(reverse('core:recommendations_summary_api')).json()
        self.assertEqual(sum_a['study_level'], Course.DEGREE_BACHELORS)
        self.assertEqual(sum_b['study_level'], Course.DEGREE_MASTERS)

        # Repeat request on client_b hits cache with zero DB queries beyond session lookup!
        res_b2 = client_b.get(reverse('core:universities_api'), {'country': 'Australia'})
        self.assertEqual(res_b2.status_code, 200)
        with self.assertNumQueries(2):
            res_b3 = client_b.get(reverse('core:universities_api'), {'country': 'Australia'})
        self.assertEqual(res_b3.status_code, 200)

        audit = generate_full_database_quality_audit()
        self.assertEqual(len(audit), 6)
        self.assertIn('missing_bangladesh_requirements', audit[0])


class Phase3DataCollectionAndAdminDashboardTests(TestCase):
    """Regression suite covering Phase 3 Steps 3-12 improvements."""

    def setUp(self):
        self.kr, _ = Country.objects.get_or_create(slug='south-korea', defaults={'name': 'South Korea'})
        self.au, _ = Country.objects.get_or_create(slug='australia', defaults={'name': 'Australia'})
        User = get_user_model()
        self.staff_user = User.objects.create_user(
            username='qa_staff', email='qa@studypath.local', password='StrongPass123!', is_staff=True, is_superuser=True
        )
        self.regular_user = User.objects.create_user(
            username='qa_regular', email='user@studypath.local', password='StrongPass123!', is_staff=False
        )

    def test_01_korea_bilingual_adapter_and_english_vs_korean_separation(self):
        from .source_adapters import get_source_adapter

        adapter = get_source_adapter('kr_university')
        kr_html = '''
        <html><body>
          <h1>Bachelor of Global Business Administration (Korean Track)</h1>
          <p>등록금: 4,200,000 KRW per semester</p>
          <p>Requirements: TOPIK Level 4</p>
          <p>Intake: Spring (March) / Fall (September)</p>
        </body></html>
        '''
        ex_kr, _, _ = adapter.parse_program_response(
            FetchResult(url='https://www.sejong.ac.kr/kor/program/bba', status=200, body=kr_html, content_type='text/html')
        )
        self.assertIsNotNone(ex_kr)
        self.assertEqual(ex_kr['degree_level'], Course.DEGREE_BACHELORS)
        self.assertEqual(ex_kr['teaching_language'], 'Korean')
        self.assertEqual(ex_kr['currency'], 'KRW')
        self.assertEqual(ex_kr['tuition_fee'], Decimal('4200000.00'))
        self.assertEqual(ex_kr['tuition_fee_period'], 'per semester')
        self.assertIn('TOPIK Level 4', ex_kr['additional_requirements'])
        self.assertIn('Spring (March)', ex_kr['intake'])

        en_html = '''
        <html><body>
          <h1>Master of Computer Science (English-taught)</h1>
          <p>100% English Track. IELTS 6.5. Intake: Fall (September)</p>
        </body></html>
        '''
        ex_en, _, _ = adapter.parse_program_response(
            FetchResult(url='https://admission.kaist.ac.kr/en/cs', status=200, body=en_html, content_type='text/html')
        )
        self.assertEqual(ex_en['degree_level'], Course.DEGREE_MASTERS)
        self.assertEqual(ex_en['teaching_language'], 'English')

    def test_02_bangladesh_policy_and_locked_field_protection_during_enrichment(self):
        from .course_discovery import enrich_university_course_details, _enrich_university_linked_policies

        uni, _ = University.objects.get_or_create(
            country=self.au,
            name='BD Policy & Lock Uni',
            defaults={
                'official_website': 'https://www.bdlock.edu.au',
                'bangladesh_requirements_url': 'https://www.bdlock.edu.au/international/bangladesh',
            },
        )
        course = Course.objects.create(
            university=uni,
            name='Bachelor of Civil Engineering',
            degree_level=Course.DEGREE_BACHELORS,
            tuition_fee=Decimal('45000.00'),
            currency='AUD',
            tuition_fee_period='per year',
            official_source_url='https://www.bdlock.edu.au/courses/civil',
            is_approved=True,
            is_active=True,
        )
        FieldSyncPolicy.objects.create(
            course=course,
            field_name='tuition_fee',
            policy=POLICY_LOCKED,
            notes='Verified manually',
        )

        pages = {
            'https://www.bdlock.edu.au/courses/civil': FetchResult(
                url='https://www.bdlock.edu.au/courses/civil',
                status=200,
                body='<html><body><h1>Bachelor of Civil Engineering</h1><p>Tuition: AUD 99,999</p><p>Duration: 4 years full-time</p><p>IELTS 6.5</p></body></html>',
            ),
            'https://www.bdlock.edu.au/international/bangladesh': FetchResult(
                url='https://www.bdlock.edu.au/international/bangladesh',
                status=200,
                body='<html><body><h1>Bangladesh Entry Requirements</h1><p>Higher Secondary Certificate (HSC): minimum GPA 4.50 out of 5.00 required. IELTS 6.5 overall.</p></body></html>',
            ),
        }
        fetcher = lambda url: pages.get(url, FetchResult(url=url, status=404))
        enrich_university_course_details(uni, max_courses=5, request_delay=0.0, fetcher=fetcher)
        _enrich_university_linked_policies(uni, fetcher, None, set())

        course.refresh_from_db()
        # Locked tuition_fee MUST remain 45000.00, while duration & IELTS enrich cleanly!
        self.assertEqual(course.tuition_fee, Decimal('45000.00'))
        self.assertEqual(course.duration, '4 years')
        self.assertEqual(course.min_ielts_overall, Decimal('6.5'))
        self.assertTrue(
            AcademicRequirement.objects.filter(course=course, applicant_country='Bangladesh').exists()
        )

    def test_03_admin_data_quality_dashboard_permissions_and_xlsx_export(self):
        dash_url = reverse('admin:core_course_data_quality')
        xlsx_url = reverse('admin:core_course_export_missing_xlsx')

        # Non-staff user MUST NOT access Admin dashboard or export
        non_staff_client = Client()
        non_staff_client.force_login(self.regular_user)
        self.assertEqual(non_staff_client.get(dash_url).status_code, 302)
        self.assertEqual(non_staff_client.get(xlsx_url).status_code, 302)

        # Staff admin loads dashboard, exports valid .xlsx, and retries failed queue tasks
        staff_client = Client()
        staff_client.force_login(self.staff_user)
        res_dash = staff_client.get(dash_url)
        self.assertEqual(res_dash.status_code, 200)
        self.assertContains(res_dash, 'Data Quality Dashboard')
        self.assertContains(res_dash, 'Country-Wise Data Quality Coverage')

        res_xlsx = staff_client.get(xlsx_url)
        self.assertEqual(res_xlsx.status_code, 200)
        self.assertIn('spreadsheetml.sheet', res_xlsx['Content-Type'])
        self.assertTrue(res_xlsx.content.startswith(b'PK'))

        uni, _ = University.objects.get_or_create(
            country=self.kr, name='Queue Retry U', defaults={'official_website': 'https://queue-retry.ac.kr'}
        )
        t = CrawlQueueTask.objects.create(university=uni, country=self.kr, status=CrawlQueueTask.STATUS_FAILED, last_error='timeout')
        res_post = staff_client.post(dash_url, {'action_type': 'retry_failed'})
        self.assertEqual(res_post.status_code, 302)
        t.refresh_from_db()
        self.assertEqual(t.status, CrawlQueueTask.STATUS_PENDING)

    def test_04_debug_only_qa_503_hook_isolated_from_production(self):
        from django.test import override_settings

        uni, _ = University.objects.get_or_create(
            country=self.au, name='QA Retry Uni', slug='qa-retry-uni', defaults={'official_website': 'https://qa-retry.edu.au'}
        )
        url = reverse('core:university_courses_api', kwargs={'slug': uni.slug})
        c = Client()
        c.cookies['__qa_sim_503'] = '1'
        with override_settings(DEBUG=True):
            self.assertEqual(c.get(url).status_code, 503)
        with override_settings(DEBUG=False):
            self.assertEqual(c.get(url).status_code, 200)

        # Verify one-shot DEBUG retry sequence (?q=__qa_sim_503 -> 503 first, 200 on Retry)
        c2 = Client()
        with override_settings(DEBUG=True):
            self.assertEqual(c2.get(url, {'q': '__qa_sim_503'}).status_code, 503)
            self.assertEqual(c2.get(url, {'q': '__qa_sim_503'}).status_code, 200)


class Phase4AutonomousPipelineTests(TestCase):
    """Comprehensive Phase 4 verification across autonomous discovery, verification, queues, and matching."""

    def setUp(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        self.au, _ = Country.objects.get_or_create(name='Australia', slug='australia', defaults={'display_order': 1})
        self.kr, _ = Country.objects.get_or_create(name='South Korea', slug='south-korea', defaults={'display_order': 6})
        self.uk, _ = Country.objects.get_or_create(name='United Kingdom', slug='united-kingdom', defaults={'display_order': 2})
        self.staff_user = User.objects.create_user(username='p4_admin', password='Password123!', is_staff=True, is_superuser=True)
        self.student = StudentProfile.objects.create(
            first_name='Tariq',
            last_name='Ahmed',
            mobile='+8801700001122',
            email='tariq.p4@example.com',
            ssc_gpa=Decimal('5.00'),
            ssc_passing_year=2020,
            hsc_gpa=Decimal('4.90'),
            hsc_passing_year=2022,
            ielts_overall=Decimal('6.5'),
        )

    def test_01_institution_classification_excludes_non_degree_vocational_and_stores_branch(self):
        from core.services.university_discovery import UniversityDiscoveryService, classify_institution_profile

        ok1, t1, s1 = classify_institution_profile('University of Queensland', 'Australia')
        self.assertTrue(ok1)
        self.assertEqual(t1, University.INSTITUTION_TYPE_PUBLIC)
        self.assertEqual(s1, University.INSTITUTION_STATUS_ACTIVE)

        ok2, t2, _ = classify_institution_profile('TAFE Queensland Vocational Skills Centre', 'Australia')
        self.assertFalse(ok2)
        self.assertEqual(t2, University.INSTITUTION_TYPE_VOCATIONAL)

        ok3, t3, _ = classify_institution_profile('Monash University Malaysia Campus', 'Malaysia')
        self.assertTrue(ok3)
        self.assertEqual(t3, University.INSTITUTION_TYPE_BRANCH)

        svc = UniversityDiscoveryService(fetcher=lambda u: FetchResult(url=u, status=404))
        created, _, _ = svc._upsert_discovered_records(
            self.au,
            'TEQSA National Register',
            'https://www.teqsa.gov.au/',
            [
                {'name': 'National Tech University', 'official_website': 'https://ntu.edu.au'},
                {'name': 'Random Vocational Skills TAFE College', 'official_website': 'https://tafe.edu.au'},
            ],
        )
        self.assertEqual(created, 1)
        self.assertTrue(University.objects.filter(name='National Tech University').exists())
        self.assertFalse(University.objects.filter(name='Random Vocational Skills TAFE College').exists())

    def test_02_domain_change_detection_and_sitemap_in_robots(self):
        from core.course_discovery import _seed_urls_from_sitemap
        from core.services.university_discovery import OfficialDomainVerificationService

        uni = University.objects.create(
            country=self.au,
            name='Legacy Tech University',
            official_website='https://old-tech.edu.au',
            official_domain='old-tech.edu.au',
        )

        def mock_fetcher(url):
            if url.endswith('/robots.txt'):
                return FetchResult(url=url, status=200, body='User-agent: *\nAllow: /\nSitemap: https://new-tech.edu.au/custom-courses-sitemap.xml\n')
            if 'custom-courses-sitemap.xml' in url:
                return FetchResult(url=url, status=200, body='<urlset><url><loc>https://new-tech.edu.au/courses/bachelor-of-data-science</loc></url></urlset>')
            return FetchResult(
                url='https://new-tech.edu.au/',
                status=200,
                body='<html><head></head><body><h1>Legacy Tech University</h1><a href="/international">International</a></body></html>',
            )

        res = OfficialDomainVerificationService.verify_university_website(uni, fetcher=mock_fetcher)
        self.assertTrue(res['verified'])
        uni.refresh_from_db()
        self.assertEqual(uni.official_domain, 'new-tech.edu.au')
        self.assertTrue(UniversityAlias.objects.filter(university=uni, alias_name='old-tech.edu.au').exists())

        sm_urls = _seed_urls_from_sitemap('https://new-tech.edu.au/', mock_fetcher, None, limit=10)
        self.assertIn('https://new-tech.edu.au/courses/bachelor-of-data-science', sm_urls)

    def test_03_pypdf_page_marker_provenance_and_conflict_guard(self):
        from core.course_discovery import validate_and_classify_course_data
        from core.services.ai_extractor import extract_text_from_pdf_bytes
        from pypdf import PdfWriter

        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        import io
        buf = io.BytesIO()
        writer.write(buf)
        # Blank valid PDF executes pypdf path without crashing
        self.assertEqual(extract_text_from_pdf_bytes(buf.getvalue()), '')

        uni = University.objects.create(country=self.uk, name='Oxfordshire Tech Uni', official_website='https://oxtech.ac.uk')
        bad_currency = {
            'name': 'Bachelor of Robotics',
            'degree_level': Course.DEGREE_BACHELORS,
            'currency': 'MYR',
            'tuition_fee': Decimal('25000.00'),
            'official_source_url': 'https://oxtech.ac.uk/courses/robotics',
        }
        status_bad, conflicts, _ = validate_and_classify_course_data(uni, bad_currency)
        self.assertEqual(status_bad, Course.VERIF_CONFLICTING)
        self.assertTrue(conflicts)

        good_uk = {
            'name': 'Bachelor of Robotics',
            'degree_level': Course.DEGREE_BACHELORS,
            'currency': 'GBP',
            'tuition_fee': Decimal('25000.00'),
            'tuition_fee_period': 'per year',
            'min_ielts_overall': Decimal('6.5'),
            'official_source_url': 'https://oxtech.ac.uk/courses/robotics',
        }
        status_ok, conflicts_ok, _ = validate_and_classify_course_data(uni, good_uk)
        self.assertEqual(status_ok, Course.VERIF_VERIFIED)
        self.assertEqual(conflicts_ok, [])

    def test_04_country_policy_precedence_and_evidence_auto_publish(self):
        from core.course_discovery import resolve_field_policy, run_university_discovery_sync
        from core.models import POLICY_AUTO_UPDATE, POLICY_LOCKED

        self.kr.sync_update_policy = POLICY_LOCKED
        self.kr.save(update_fields=['sync_update_policy'])
        uni = University.objects.create(
            country=self.kr,
            name='Seoul Robotics Univ',
            official_website='https://sru.ac.kr',
            course_catalogue_url='https://sru.ac.kr/en/programs',
        )
        course = Course.objects.create(
            university=uni,
            name='Bachelor of AI Engineering',
            degree_level=Course.DEGREE_BACHELORS,
            tuition_fee=Decimal('4500000.00'),
            currency='KRW',
            tuition_fee_period='per semester',
            official_source_url='https://sru.ac.kr/en/programs/ai',
            is_approved=True,
            is_demo=False,
        )
        pol, reason = resolve_field_policy(course, 'tuition_fee')
        self.assertEqual(pol, POLICY_LOCKED)
        self.assertIn('Country-level', reason)

        # Reset country policy and test evidence-based staging auto-publish + HTTP 304
        self.kr.sync_update_policy = POLICY_AUTO_UPDATE
        self.kr.save(update_fields=['sync_update_policy'])

        def mock_kr(url):
            if 'robots.txt' in url:
                return FetchResult(url=url, status=200, body='User-agent: *\nAllow: /\n')
            if url == 'https://sru.ac.kr/en/programs':
                return FetchResult(
                    url=url,
                    status=200,
                    body='<html><body><a href="/en/programs/cyber">Bachelor of Cyber Security</a></body></html>',
                )
            if url == 'https://sru.ac.kr/en/programs/cyber':
                return FetchResult(
                    url=url,
                    status=200,
                    body='<html><body><h1>Bachelor of Cyber Security</h1><p>English and Korean tracks available</p><p>Tuition fee 5,200,000 KRW per semester</p><p>Minimum GPA of 4.00 out of 5.00</p><p>TOPIK Level 4</p><p>IELTS 6.0</p></body></html>',
                )
            if url == 'https://sru.ac.kr/en/programs/ai':
                return FetchResult(url=url, status=304)
            if 'Computer_Science_Major.do' in url:
                return FetchResult(url=url, status=200, body='<html><body><h1>Computer Science (Undergraduate Major)</h1><p>Tuition fee 4,800,000 KRW per semester</p><p>TOPIK Level 3</p></body></html>')
            if 'Business_Administration_Major.do' in url:
                return FetchResult(url=url, status=200, body='<html><body><h1>Business Administration (Undergraduate Major)</h1><p>Tuition fee 4,600,000 KRW per semester</p></body></html>')
            return FetchResult(url=url, status=404)

        run = run_university_discovery_sync(uni, fetcher=mock_kr, max_pages=6, request_delay=0.0, auto_publish=True)
        self.assertEqual(run.status, SourceSyncRun.STATUS_SUCCESS)
        new_c = Course.objects.filter(university=uni, name='Bachelor of Cyber Security').first()
        self.assertIsNotNone(new_c)
        self.assertTrue(new_c.is_approved)
        self.assertTrue(new_c.is_verified)
        self.assertIn('TOPIK Level 4', new_c.topik_requirement or new_c.additional_requirements)

        ev = evaluate_course_eligibility(self.student, new_c)
        self.assertIn(ev['overall_status'], (EligibilityResult.STATUS_ELIGIBLE, EligibilityResult.STATUS_POTENTIALLY_ELIGIBLE))
        self.assertTrue(any('TOPIK' in r for r in ev['reasons']))

    def test_05_queue_pause_resume_stop_and_admin_dashboard_controls(self):
        from core.services.automation_pipeline import GlobalAutomationPipeline, MissingDataRecoveryService

        uni = University.objects.create(country=self.au, name='Pause Test Uni', official_website='https://pausetest.edu.au')
        added = MissingDataRecoveryService.enqueue_incomplete_targets(country=self.au)
        self.assertGreaterEqual(added, 1)

        GlobalAutomationPipeline.set_control_state(SyncSettings.CONTROL_PAUSED, 'Test Pause')
        paused_res = GlobalAutomationPipeline.process_queue_batch(max_tasks=5, country=self.au)
        self.assertTrue(paused_res['stopped_early'])
        self.assertEqual(paused_res['processed'], 0)

        GlobalAutomationPipeline.set_control_state(SyncSettings.CONTROL_IDLE, 'Ready')
        dash_url = reverse('admin:core_course_data_quality')
        client = Client()
        client.force_login(self.staff_user)
        self.assertEqual(client.post(dash_url, {'action_type': 'pause_sync'}).status_code, 302)
        self.assertEqual(SyncSettings.get_solo().sync_control_state, SyncSettings.CONTROL_PAUSED)
        self.assertEqual(client.post(dash_url, {'action_type': 'stop_sync'}).status_code, 302)
        self.assertEqual(SyncSettings.get_solo().sync_control_state, SyncSettings.CONTROL_STOPPED)
        res_get = client.get(dash_url)
        self.assertEqual(res_get.status_code, 200)
        self.assertContains(res_get, 'Drafts vs Unapproved')
        self.assertContains(res_get, 'Queue Progress')

    def test_06_uk_heading_tuition_kr_oia_dir_and_bd_metric_reconciliation(self):
        from core.course_discovery import run_university_discovery_sync
        from core.services.ai_extractor import AiAssistedExtractor
        from core.source_adapters import generate_full_database_quality_audit

        # 1. Verify heading-based International tuition extraction ("International\n£23,200")
        uk_txt = (
            'Fees & funding\nAll fees shown are annual.\nScotland\n2026/27: £9,790\n'
            'International\n£23,200\nAdditional costs apply.'
        )
        parsed = AiAssistedExtractor.extract_structured_fields(uk_txt, 'https://www.strath.ac.uk/courses/accounting/')
        self.assertIsNotNone(parsed['tuition'])
        self.assertEqual(parsed['tuition']['currency'], 'GBP')
        self.assertEqual(parsed['tuition']['raw_amount'], Decimal('23200.00'))
        self.assertEqual(parsed['tuition']['fee_unit'], 'per year')

        # 2. Verify South Korea oia. subdomain fallback & Undergraduate_Academic_Departments extraction
        kr_uni = University.objects.create(country=self.kr, name='Hallym Global Univ', official_website='https://www.hallym.ac.kr/')

        def mock_oia(url):
            if 'robots.txt' in url:
                return FetchResult(url=url, status=200, body='User-agent: *\nAllow: /\n')
            if url == 'https://www.hallym.ac.kr/':
                return FetchResult(url=url, status=200, body='<html><body><script>tiny()</script></body></html>')
            if url == 'https://oia.hallym.ac.kr/':
                return FetchResult(
                    url=url,
                    status=200,
                    body='<html><body><nav><a href="/eng/academics/Undergraduate_Academic_Departments.do">Academic Departments</a></nav></body></html>',
                )
            if 'Undergraduate_Academic_Departments.do' in url:
                return FetchResult(
                    url=url,
                    status=200,
                    body=(
                        '<html><body><h1>Undergraduate Academic Departments</h1>'
                        '<a href="/eng/academics/Computer_Science_Major.do">Computer Science</a>'
                        '<a href="/eng/academics/Business_Administration_Major.do">Business Administration</a>'
                        '<a href="/eng/academics/Overview.do">Overview</a>'
                        '</body></html>'
                    ),
                )
            if 'Computer_Science_Major.do' in url:
                return FetchResult(url=url, status=200, body='<html><body><h1>Computer Science (Undergraduate Major)</h1><p>Tuition fee 4,800,000 KRW per semester</p><p>TOPIK Level 3</p></body></html>')
            if 'Business_Administration_Major.do' in url:
                return FetchResult(url=url, status=200, body='<html><body><h1>Business Administration (Undergraduate Major)</h1><p>Tuition fee 4,600,000 KRW per semester</p></body></html>')
            return FetchResult(url=url, status=404)

        run = run_university_discovery_sync(kr_uni, fetcher=mock_oia, max_pages=4, request_delay=0.0, auto_publish=True)
        self.assertIn(run.status, (SourceSyncRun.STATUS_SUCCESS, SourceSyncRun.STATUS_PARTIAL))
        self.assertTrue(Course.objects.filter(university=kr_uni, name__icontains='Computer Science', degree_level=Course.DEGREE_BACHELORS).exists())
        self.assertFalse(Course.objects.filter(university=kr_uni, name__icontains='Overview').exists())

        # 3. Verify bd_rules_covered + missing_bangladesh_requirements == total_active_courses for every country
        audit = generate_full_database_quality_audit()
        for row in audit:
            self.assertEqual(
                row['bd_rules_covered'] + row['missing_bangladesh_requirements'],
                row['total_active_courses'],
            )


class Phase42QualityCorrectionTests(TestCase):
    """Phase 4.2 regression tests for language Unknown guard, annual vs total fees, title cleaning, BD rules, matching, locks, and queue resume."""

    def setUp(self):
        self.au, _ = Country.objects.get_or_create(slug='australia', defaults={'name': 'Australia', 'display_order': 1})
        self.uk, _ = Country.objects.get_or_create(slug='united-kingdom', defaults={'name': 'United Kingdom', 'display_order': 2})
        self.my, _ = Country.objects.get_or_create(slug='malaysia', defaults={'name': 'Malaysia', 'display_order': 5})
        self.kr, _ = Country.objects.get_or_create(slug='south-korea', defaults={'name': 'South Korea', 'display_order': 6})

    def test_01_unknown_teaching_language_default_and_no_false_verified_match(self):
        from .course_discovery import extract_course_from_html
        from .eligibility import evaluate_course_eligibility
        from .services.data_quality_repair import audit_and_fix_teaching_languages

        extracted, reason, _ = extract_course_from_html(
            '<html><body><h1>Master of AI</h1><p>Tuition fee KRW 4,500,000 per semester</p></body></html>',
            'https://www.sejong.ac.kr/grad/ai',
        )
        self.assertIsNotNone(extracted)
        self.assertEqual(extracted['teaching_language'], Course.TEACHING_LANG_UNKNOWN)

        uni = University.objects.create(country=self.kr, name='Sejong Test', official_website='https://www.sejong.ac.kr/')
        # Unverified English default should become Unknown via repair audit
        kr_course = Course.objects.create(
            university=uni,
            name='글로벌자유전공학부',
            degree_level=Course.DEGREE_BACHELORS,
            teaching_language='English',
            min_hsc_gpa=Decimal('4.00'),
            min_ielts_overall=Decimal('6.0'),
            official_source_url='https://www.sejong.ac.kr/kor/liberal',
            verification_date=date(2026, 12, 15),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        # Another course has locked teaching_language and must stay preserved
        locked_course = Course.objects.create(
            university=uni,
            name='Bachelor of Computer Engineering',
            degree_level=Course.DEGREE_BACHELORS,
            teaching_language='English',
            official_source_url='https://www.sejong.ac.kr/eng/ce',
            is_approved=True,
            is_active=True,
        )
        FieldSyncPolicy.objects.create(course=locked_course, field_name='teaching_language', policy=POLICY_LOCKED)

        audit_res = audit_and_fix_teaching_languages(apply=True)
        self.assertGreaterEqual(audit_res['set_unknown'], 1)
        kr_course.refresh_from_db()
        locked_course.refresh_from_db()
        self.assertEqual(kr_course.teaching_language, Course.TEACHING_LANG_UNKNOWN)
        self.assertEqual(locked_course.teaching_language, Course.TEACHING_LANG_ENGLISH)
        self.assertTrue(CourseChangeHistory.objects.filter(course=kr_course, field_name='teaching_language', new_value='Unknown').exists())

        profile = StudentProfile.objects.create(
            first_name='Tariq', last_name='Hasan', mobile='+8801712340000', email='tariq@example.com',
            ssc_gpa=Decimal('4.90'), ssc_passing_year=2021, hsc_gpa=Decimal('4.80'), hsc_passing_year=2023,
            ielts_overall=Decimal('6.5'),
        )
        ev = evaluate_course_eligibility(profile, kr_course)
        self.assertNotEqual(ev['overall_status'], EligibilityResult.STATUS_ELIGIBLE)
        self.assertEqual(ev['status_label'], 'Potential Match')

    def test_02_tuition_fee_annual_vs_total_deposit_credit_domestic_and_lock(self):
        from .services.ai_extractor import AiAssistedExtractor
        from .services.data_quality_repair import audit_and_fix_tuition_fees

        # Extractor must reject £3,000 deposit and keep £11,600/none cleanly or reject domestic £11,600
        bham_txt = 'Fees (UK/Ireland)\nAnnual tuition fee: £11,600\nInternational students will need to pay a £3,000 deposit within one month of receiving an offer.'
        bham_parsed = AiAssistedExtractor.extract_structured_fields(bham_txt, 'https://www.birmingham.ac.uk/endodontics')
        self.assertEqual(bham_parsed['initial_deposit'], 'GBP 3000.00')
        self.assertIsNone(bham_parsed['tuition'])

        # Repair UTAS AUD 513,607 total vs AUD 92,950 annual
        utas = University.objects.create(country=self.au, name='University of Tasmania Test', official_website='https://www.utas.edu.au/')
        utas_med = Course.objects.create(
            university=utas,
            name='Bachelor of Medical Science and Doctor of Medicine',
            degree_level=Course.DEGREE_BACHELORS,
            tuition_fee=Decimal('513607.00'),
            currency='AUD',
            tuition_fee_period='per year',
            official_source_url='https://www.utas.edu.au/courses/h3x',
            is_approved=True,
            is_active=True,
        )
        TuitionFee.objects.create(
            course=utas_med,
            applicant_category='International',
            fee_type='annual',
            currency='AUD',
            annual_fee=Decimal('513607.00'),
            supporting_text='international student tuition fee: $92,950',
        )

        # Repair Birmingham deposit + UM total MYR fee + Manchester per 30 credits
        bham = University.objects.create(country=self.uk, name='University of Birmingham Test', official_website='https://www.birmingham.ac.uk/')
        bham_msc = Course.objects.create(
            university=bham, name='Endodontics MSc', degree_level=Course.DEGREE_MASTERS,
            tuition_fee=Decimal('3000.00'), currency='GBP', tuition_fee_period='per year',
            official_source_url='https://www.birmingham.ac.uk/endodontics', is_approved=True, is_active=True,
        )
        TuitionFee.objects.create(course=bham_msc, fee_type='annual', currency='GBP', annual_fee=Decimal('3000.00'), supporting_text='will need to pay a £3,000')

        um = University.objects.create(country=self.my, name='Universiti Malaya Test', official_website='https://study.um.edu.my/')
        um_acc = Course.objects.create(
            university=um, name='Bachelor in Accounting', degree_level=Course.DEGREE_BACHELORS,
            tuition_fee=Decimal('99100.00'), currency='MYR', tuition_fee_period='',
            official_source_url='https://study.um.edu.my/acc', is_approved=True, is_active=True,
        )

        man = University.objects.create(country=self.uk, name='University of Manchester Test', official_website='https://www.manchester.ac.uk/')
        man_mla = Course.objects.create(
            university=man, name='Master of Landscape Architecture MLA', degree_level=Course.DEGREE_MASTERS,
            tuition_fee=Decimal('4750.00'), currency='GBP', tuition_fee_period='per year',
            official_source_url='https://www.manchester.ac.uk/mla', is_approved=True, is_active=True,
        )

        # Locked tuition_fee must remain untouched
        locked_course = Course.objects.create(
            university=man, name='MSc Data Science Locked', degree_level=Course.DEGREE_MASTERS,
            tuition_fee=Decimal('130000.00'), currency='GBP', tuition_fee_period='per year',
            is_approved=True, is_active=True,
        )
        FieldSyncPolicy.objects.create(course=locked_course, field_name='tuition_fee', policy=POLICY_LOCKED)

        res = audit_and_fix_tuition_fees(apply=True)
        self.assertGreaterEqual(res['utas_split_total_vs_annual'], 1)
        self.assertGreaterEqual(res['deposit_moved'], 1)
        self.assertGreaterEqual(res['total_program_moved'], 1)
        self.assertGreaterEqual(res['per_credit_moved'], 1)

        utas_med.refresh_from_db()
        bham_msc.refresh_from_db()
        um_acc.refresh_from_db()
        man_mla.refresh_from_db()
        locked_course.refresh_from_db()

        self.assertEqual(utas_med.tuition_fee, Decimal('92950.00'))
        self.assertEqual(utas_med.total_program_fee, Decimal('513607.00'))
        self.assertEqual(utas_med.tuition_fee_period, 'per year')
        self.assertIsNone(bham_msc.tuition_fee)
        self.assertEqual(bham_msc.initial_deposit, 'GBP 3000.00')
        self.assertIsNone(um_acc.tuition_fee)
        self.assertEqual(um_acc.total_program_fee, Decimal('99100.00'))
        self.assertEqual(um_acc.tuition_fee_period, 'total program')
        self.assertIsNone(man_mla.tuition_fee)
        self.assertEqual(man_mla.per_credit_fee, 'GBP 4750.00 per 30 credits')
        self.assertEqual(locked_course.tuition_fee, Decimal('130000.00'))

    def test_03_course_name_cleaning_bd_reclassification_and_finite_queue_resume(self):
        from .services.automation_pipeline import GlobalAutomationPipeline, MissingDataRecoveryService
        from .services.data_quality_repair import audit_and_clean_bd_requirements, audit_and_clean_course_names
        from .source_adapters import generate_full_database_quality_audit

        strath = University.objects.create(country=self.uk, name='University of Strathclyde Test', official_website='https://www.strath.ac.uk/')
        c_dirty = Course.objects.create(
            university=strath,
            name='BA Hons Accounting Professional servicesOnline services',
            degree_level=Course.DEGREE_BACHELORS,
            official_source_url='https://www.strath.ac.uk/courses/acc',
            is_approved=True,
            is_active=True,
        )
        c_junk = Course.objects.create(
            university=strath,
            name='Learn more',
            degree_level=Course.DEGREE_MASTERS,
            official_source_url='https://www.strath.ac.uk/learn-more',
            is_approved=True,
            is_active=True,
        )
        # Bogus Bangladesh row without BD terms vs genuine BD row
        AcademicRequirement.objects.create(
            course=c_dirty,
            applicant_country='Bangladesh',
            qualification_level=Course.DEGREE_BACHELORS,
            supporting_text='entry requirements, or fees, or to discontinue programmes. Applicants SAT/ACT.',
        )
        c_real_bd = Course.objects.create(
            university=strath,
            name='BSc Software Engineering',
            degree_level=Course.DEGREE_BACHELORS,
            official_source_url='https://www.strath.ac.uk/courses/se',
            is_approved=True,
            is_active=True,
        )
        AcademicRequirement.objects.create(
            course=c_real_bd,
            applicant_country='Bangladesh',
            qualification_level=Course.DEGREE_BACHELORS,
            minimum_gpa=Decimal('4.50'),
            maximum_gpa_scale=Decimal('5.00'),
            supporting_text='Bangladesh Higher Secondary Certificate (HSC) GPA 4.50 out of 5.00 required.',
        )

        name_res = audit_and_clean_course_names(apply=True)
        bd_res = audit_and_clean_bd_requirements(apply=True)
        c_dirty.refresh_from_db()
        c_junk.refresh_from_db()

        self.assertEqual(c_dirty.name, 'BA Hons Accounting')
        self.assertFalse(c_junk.is_approved)
        self.assertTrue(CourseChangeHistory.objects.filter(course=c_dirty, field_name='name').exists())
        self.assertGreaterEqual(bd_res['reclassified_generic_rows'], 1)
        self.assertEqual(bd_res['verified_bd_rows'], 1)

        uk_row = next(r for r in generate_full_database_quality_audit() if r['country'] == 'United Kingdom')
        self.assertEqual(uk_row['explicit_bd_specific'], 1)
        self.assertEqual(uk_row['explicit_bd_specific'] + uk_row['missing_bangladesh_requirements'], uk_row['total_active_courses'])
        self.assertGreaterEqual(uk_row['official_equivalency_rules'] + uk_row['generic_academic_requirements'], 0)

        # Finite queue deduplication & process_all_permitted_queue resume test
        first_added = MissingDataRecoveryService.enqueue_incomplete_targets(country=self.uk)
        second_added = MissingDataRecoveryService.enqueue_incomplete_targets(country=self.uk)
        self.assertGreater(first_added, 0)
        self.assertEqual(second_added, 0)
        agg = GlobalAutomationPipeline.process_all_permitted_queue(
            country=self.uk,
            batch_size=5,
            max_batches=3,
            fetcher=lambda u: FetchResult(url=u, status=403, body='Access denied'),
        )
        self.assertGreaterEqual(agg['processed'], 1)
        # Re-enqueuing blocked tasks must NOT create duplicates
        third_added = MissingDataRecoveryService.enqueue_incomplete_targets(country=self.uk)
        self.assertEqual(third_added, 0)


class Phase5PolicyInheritanceAndMatchingTests(TestCase):
    def setUp(self):
        self.au, _ = Country.objects.get_or_create(slug='australia', defaults={'name': 'Australia', 'is_active': True})
        self.uk, _ = Country.objects.get_or_create(slug='united-kingdom', defaults={'name': 'United Kingdom', 'is_active': True})
        self.uni = University.objects.create(
            country=self.uk,
            name='Manchester Test University',
            official_website='https://www.manchester-test.ac.uk',
            is_active=True,
            is_demo=False,
        )
        self.pg_cs = Course.objects.create(
            university=self.uni,
            name='MSc Advanced Computer Science',
            degree_level=Course.DEGREE_MASTERS,
            faculty_department='Faculty of Science and Engineering',
            official_source_url='https://www.manchester-test.ac.uk/msc-cs',
            is_verified=True,
            verification_date=date.today(),
            is_approved=True,
            is_active=True,
            teaching_language='Unknown',
        )
        self.pg_nursing = Course.objects.create(
            university=self.uni,
            name='MSc Nursing Studies',
            degree_level=Course.DEGREE_MASTERS,
            faculty_department='Faculty of Biology Medicine and Health',
            official_source_url='https://www.manchester-test.ac.uk/msc-nursing',
            min_ielts_overall=Decimal('7.0'),
            min_ielts_listening=Decimal('7.0'),
            min_ielts_reading=Decimal('7.0'),
            min_ielts_writing=Decimal('7.0'),
            min_ielts_speaking=Decimal('7.0'),
            is_verified=True,
            verification_date=date.today(),
            is_approved=True,
            is_active=True,
        )
        self.ug_eng = Course.objects.create(
            university=self.uni,
            name='BEng Civil Engineering',
            degree_level=Course.DEGREE_BACHELORS,
            official_source_url='https://www.manchester-test.ac.uk/beng-civil',
            is_verified=True,
            verification_date=date.today(),
            is_approved=True,
            is_active=True,
            teaching_language='Unknown',
        )

    def test_policy_inheritance_precedence_exceptions_and_provenance(self):
        from core.services.policy_engine import resolve_effective_course_policies

        # Degree-level Bangladesh policy + university English baseline + teaching language policy + stricter Faculty rule
        UniversityAdmissionPolicy.objects.create(
            university=self.uni,
            policy_scope=UniversityAdmissionPolicy.SCOPE_DEGREE,
            policy_type=UniversityAdmissionPolicy.TYPE_BANGLADESH,
            degree_level=Course.DEGREE_MASTERS,
            applicant_country='Bangladesh',
            min_bachelor_cgpa=Decimal('3.00'),
            bd_three_year_bachelor_policy='pathway_required',
            bd_four_year_bachelor_policy='accepted',
            pathway_option="Pre-Master's available for 3-year degrees",
            official_source_url='https://www.manchester-test.ac.uk/bangladesh',
            verification_date=date.today(),
            supporting_text='Bangladesh 4-year Honours CGPA 3.00/4.00 required.',
        )
        UniversityAdmissionPolicy.objects.create(
            university=self.uni,
            policy_scope=UniversityAdmissionPolicy.SCOPE_FACULTY,
            policy_type=UniversityAdmissionPolicy.TYPE_BANGLADESH,
            degree_level=Course.DEGREE_MASTERS,
            applicant_country='Bangladesh',
            faculty_name='Faculty of Biology Medicine and Health',
            min_bachelor_cgpa=Decimal('3.30'),
            official_source_url='https://www.manchester-test.ac.uk/fbmh-bd',
            verification_date=date.today(),
        )
        UniversityAdmissionPolicy.objects.create(
            university=self.uni,
            policy_scope=UniversityAdmissionPolicy.SCOPE_DEGREE,
            policy_type=UniversityAdmissionPolicy.TYPE_ENGLISH,
            degree_level=Course.DEGREE_MASTERS,
            applicant_country='International',
            min_ielts_overall=Decimal('6.5'),
            min_ielts_listening=Decimal('6.0'),
            min_ielts_reading=Decimal('6.0'),
            min_ielts_writing=Decimal('6.0'),
            min_ielts_speaking=Decimal('6.0'),
            min_pte_overall=59,
            official_source_url='https://www.manchester-test.ac.uk/pg-english',
            verification_date=date.today(),
        )
        UniversityAdmissionPolicy.objects.create(
            university=self.uni,
            policy_scope=UniversityAdmissionPolicy.SCOPE_UNIVERSITY,
            policy_type=UniversityAdmissionPolicy.TYPE_TEACHING_LANG,
            degree_level=UniversityAdmissionPolicy.DEGREE_ALL,
            applicant_country='International',
            teaching_language='English',
            official_source_url='https://www.manchester-test.ac.uk/english-delivery',
            verification_date=date.today(),
            supporting_text='All taught courses are delivered in English.',
        )

        # General PG course inherits PG Bangladesh 3.00, IELTS 6.5 (bands 6.0), PTE 59, teaching language English
        res_cs = resolve_effective_course_policies(self.pg_cs)
        self.assertEqual(res_cs['min_bachelor_cgpa'], Decimal('3.00'))
        self.assertEqual(res_cs['min_ielts_overall'], Decimal('6.5'))
        self.assertEqual(res_cs['min_ielts_writing'], Decimal('6.0'))
        self.assertEqual(res_cs['min_pte_overall'], 59)
        self.assertEqual(res_cs['teaching_language'], 'English')
        self.assertGreaterEqual(len(res_cs['provenance_items']), 3)

        # Nursing exception preserves stricter IELTS 7.0 + stricter faculty CGPA 3.30
        res_nursing = resolve_effective_course_policies(self.pg_nursing)
        self.assertEqual(res_nursing['min_ielts_overall'], Decimal('7.0'))
        self.assertEqual(res_nursing['min_bachelor_cgpa'], Decimal('3.30'))

        # CSE 3.20 + IELTS 6.5 (no band < 6.0) profile with missing tuition should be Verified Match for MSc CS and Improvement Required for Nursing
        profile = StudentProfile.objects.create(
            first_name='Tariq',
            last_name='Hasan',
            mobile='01712345678',
            email='tariq@example.com',
            ssc_gpa=Decimal('4.80'),
            ssc_passing_year=2017,
            hsc_gpa=Decimal('4.60'),
            hsc_passing_year=2019,
            bachelor_cgpa=Decimal('3.20'),
            bachelor_passing_year=2024,
            bachelor_subject_raw='Computer Science and Engineering',
            bachelor_subject_normalized='Computer Science',
            ielts_overall=Decimal('6.5'),
        )
        bands = {'listening': 6.5, 'reading': 6.5, 'writing': 6.0, 'speaking': 6.5}
        ev_cs = evaluate_course_eligibility(profile, self.pg_cs, student_english_bands=bands)
        self.assertEqual(ev_cs['overall_status'], EligibilityResult.STATUS_ELIGIBLE)
        self.assertEqual(ev_cs['effective_teaching_language'], 'English')
        self.assertTrue(ev_cs['is_eligible_for_display'])

        # Missing band scores on profile -> must NOT report Verified Match when band mins exist
        ev_cs_nobands = evaluate_course_eligibility(profile, self.pg_cs, student_english_bands=None)
        self.assertEqual(ev_cs_nobands['overall_status'], EligibilityResult.STATUS_PROFILE_INCOMPLETE)

        # Nursing IELTS 7.0 fails -> excluded with clear explanation
        ev_nurs = evaluate_course_eligibility(profile, self.pg_nursing, student_english_bands=bands)
        self.assertIn(ev_nurs['overall_status'], (EligibilityResult.STATUS_NOT_ELIGIBLE, EligibilityResult.STATUS_IMPROVEMENT_REQUIRED))
        self.assertFalse(ev_nurs['is_eligible_for_display'])

        # Unknown teaching language blocks Verified Match even when GPAs/English match;
        # instead it classifies conservatively as Potential Match until official language is verified.
        UniversityAdmissionPolicy.objects.filter(
            university=self.uni, policy_type=UniversityAdmissionPolicy.TYPE_TEACHING_LANG
        ).update(teaching_language='Unknown')
        ev_unknown_lang = evaluate_course_eligibility(profile, self.pg_cs, student_english_bands=bands)
        self.assertEqual(ev_unknown_lang['overall_status'], EligibilityResult.STATUS_POTENTIALLY_ELIGIBLE)
        self.assertNotEqual(ev_unknown_lang['overall_status'], EligibilityResult.STATUS_ELIGIBLE)
        self.assertEqual(ev_unknown_lang['evaluation_categories']['teaching_language']['status'], 'unknown')

    def test_automated_bd_english_language_extraction_and_lock_protection(self):
        from core.services.policy_engine import discover_and_sync_university_policies, extract_bangladesh_policies_from_text

        html = """
        <html><body>
        <h1>Bangladesh Entry Requirements</h1>
        <p>For undergraduate entry, applicants with Bangladesh Higher Secondary Certificate (HSC) need GPA 4.00 out of 5.00.</p>
        <p>For Master's entry, a 4-year Bachelor (Honours) degree with CGPA 2.75 out of 4.00 is required. 3-year Bachelor + Master's accepted.</p>
        <p>All courses at Manchester Test University are taught and assessed in English.</p>
        <p>Postgraduate IELTS 6.5 overall with no band less than 6.0, or PTE Academic 59. Waiver if previous degree taught entirely in English.</p>
        </body></html>
        """
        self.uni.bangladesh_requirements_url = 'https://www.manchester-test.ac.uk/bangladesh'
        self.uni.save(update_fields=['bangladesh_requirements_url'])

        res = discover_and_sync_university_policies(
            self.uni,
            fetcher=lambda u: FetchResult(url=u, status=200, body=html) if 'robots.txt' not in u else FetchResult(url=u, status=404, body=''),
        )
        self.assertGreaterEqual(res['policies_created'], 3)
        self.assertEqual(res['teaching_lang_updated'], 3)
        self.pg_cs.refresh_from_db()
        self.assertEqual(self.pg_cs.teaching_language, 'English')

        # Locked policy cannot be overwritten
        bd_ug = UniversityAdmissionPolicy.objects.get(
            university=self.uni,
            policy_type=UniversityAdmissionPolicy.TYPE_BANGLADESH,
            degree_level=Course.DEGREE_BACHELORS,
        )
        self.assertEqual(bd_ug.min_hsc_gpa, Decimal('4.00'))
        bd_ug.min_hsc_gpa = Decimal('4.75')
        bd_ug.is_locked = True
        bd_ug.save()
        discover_and_sync_university_policies(
            self.uni,
            fetcher=lambda u: FetchResult(url=u, status=200, body=html) if 'robots.txt' not in u else FetchResult(url=u, status=404, body=''),
        )
        bd_ug.refresh_from_db()
        self.assertEqual(bd_ug.min_hsc_gpa, Decimal('4.75'))

        # Verify Foundation GPA does not leak into BD HSC GPA
        fake_bd = extract_bangladesh_policies_from_text(
            'Bangladesh applicants can join Foundation with Diploma CGPA 3.00 or ATAR 75.',
            source_url='https://www.manchester-test.ac.uk/fdn',
        )
        if fake_bd:
            self.assertIsNone(fake_bd[0].get('min_hsc_gpa'))

    def test_admin_dashboard_and_zero_course_audit(self):
        from core.services.policy_engine import audit_zero_course_universities, get_phase5_policy_metrics

        University.objects.create(country=self.au, name='No Domain Uni', official_website='', is_active=True)
        audit = audit_zero_course_universities()
        self.assertGreaterEqual(audit['categories']['missing_verified_domain'], 1)
        metrics = get_phase5_policy_metrics()
        self.assertIn('teaching_language_covered', metrics)

        User = get_user_model()
        staff = User.objects.create_superuser('admin_p5', 'admin@example.com', 'pass12345')
        client = Client()
        client.force_login(staff)
        resp = client.get('/admin/core/course/data-quality/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'Phase 5', resp.content)


class Phase6ConsistencySecurityAndRehearsalTests(TestCase):
    def setUp(self):
        self.uk, _ = Country.objects.get_or_create(slug='united-kingdom', defaults={'name': 'United Kingdom', 'is_active': True})
        self.uni = University.objects.create(
            country=self.uk,
            name='Manchester Rehearsal Uni',
            official_website='https://www.manchester-rehearsal.ac.uk',
            is_active=True,
        )

    def test_report_metrics_consistency_and_inferred_language_separation(self):
        from core.services.policy_engine import get_phase5_policy_metrics

        c_ver = Course.objects.create(
            university=self.uni,
            name='MSc Robotics',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language='English',
            official_source_url='https://www.manchester-rehearsal.ac.uk/robotics',
            verification_date=date.today(),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        c_unk = Course.objects.create(
            university=self.uni,
            name='MSc Data Science',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language='Unknown',
            official_source_url='https://www.manchester-rehearsal.ac.uk/ds',
            verification_date=date.today(),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        # Inferred charter policy must NEVER be counted as verified
        UniversityAdmissionPolicy.objects.create(
            university=self.uni,
            policy_scope=UniversityAdmissionPolicy.SCOPE_UNIVERSITY,
            policy_type=UniversityAdmissionPolicy.TYPE_TEACHING_LANG,
            degree_level=UniversityAdmissionPolicy.DEGREE_ALL,
            applicant_country='International',
            teaching_language='English',
            verification_status='INFERRED',
            official_source_url='https://www.manchester-rehearsal.ac.uk/english',
        )
        m = get_phase5_policy_metrics()
        self.assertGreaterEqual(m['total_courses'], 2)
        self.assertEqual(
            m['teaching_language_direct_verified']
            + m['teaching_language_policy_verified']
            + m['teaching_language_inferred_unverified']
            + m['teaching_language_unknown'],
            m['total_courses'],
        )
        self.assertEqual(
            sum(cb['total'] for cb in m['teaching_language_by_country'].values()),
            m['total_courses'],
        )
        self.assertEqual(
            sum(cb['direct_verified'] + cb['policy_verified'] for cb in m['teaching_language_by_country'].values()),
            m['teaching_language_covered'],
        )
        self.assertGreaterEqual(m['teaching_language_inferred_unverified'], 1)

    def test_marketing_slogan_quarantined_and_health_data_band_downgrade(self):
        from .course_discovery import validate_academic_program

        ok, _ = validate_academic_program('Master the unknown')
        self.assertFalse(ok)
        ok2, _ = validate_academic_program('Master your future')
        self.assertFalse(ok2)

        # Health Data Science (min band 6.5) must NOT match student with 6.0 writing band
        c_hd = Course.objects.create(
            university=self.uni,
            name='MSc Health Data Science and AI',
            degree_level=Course.DEGREE_MASTERS,
            min_ielts_overall=Decimal('6.5'),
            min_ielts_listening=Decimal('6.5'),
            min_ielts_reading=Decimal('6.5'),
            min_ielts_writing=Decimal('6.5'),
            min_ielts_speaking=Decimal('6.5'),
            teaching_language='English',
            official_source_url='https://www.manchester-rehearsal.ac.uk/hds',
            verification_date=date.today(),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        prof = StudentProfile.objects.create(
            first_name='A', last_name='B', mobile='01711223344', email='ab@example.com',
            ssc_gpa=Decimal('4.80'), ssc_passing_year=2018,
            hsc_gpa=Decimal('4.70'), hsc_passing_year=2020,
            bachelor_cgpa=Decimal('3.20'), bachelor_passing_year=2024,
            bachelor_subject_raw='Computer Science and Engineering',
            bachelor_subject_normalized='Computer Science',
            ielts_overall=Decimal('6.5'),
        )
        ev = evaluate_course_eligibility(
            prof,
            c_hd,
            student_english_bands={'listening': 6.5, 'reading': 6.5, 'writing': 6.0, 'speaking': 6.5},
        )
        self.assertEqual(ev['overall_status'], EligibilityResult.STATUS_NOT_ELIGIBLE)

    def test_profile_session_isolation(self):
        c1 = Client()
        c2 = Client()
        c1.post('/profile/save/?slim=1', {
            'first_name': 'PrivateOne', 'last_name': 'User', 'mobile': '01755551111', 'email': 'priv1@example.com',
            'ssc_gpa': '4.80', 'ssc_passing_year': '2018', 'hsc_gpa': '4.70', 'hsc_passing_year': '2020',
            'ielts_overall': '6.5',
        })
        r1 = c1.get('/api/profile/').json()
        r2 = c2.get('/api/profile/').json()
        self.assertEqual(r1.get('email'), 'priv1@example.com')
        self.assertFalse(r2.get('has_profile'))


class Phase61ImprovementsAndPerformanceTests(TestCase):
    """Phase 6.1 regression tests for 5-category evaluation, comparison UI data, KR/CA fees, and unified metrics."""

    def setUp(self):
        self.uk, _ = Country.objects.get_or_create(
            slug='united-kingdom',
            defaults={'name': 'United Kingdom', 'flag_emoji': 'GB', 'display_order': 2},
        )
        self.kr, _ = Country.objects.get_or_create(
            slug='south-korea',
            defaults={'name': 'South Korea', 'flag_emoji': 'KR', 'display_order': 6},
        )
        self.uni = University.objects.create(
            country=self.uk,
            name='Manchester Assessment University',
            slug='manchester-assessment-university',
            official_website='https://www.manchester-assess.ac.uk/',
            recognition_status=University.RECOGNITION_RECOGNIZED,
            recognition_source_url='https://www.gov.uk/check-university-award-degree',
            is_active=True,
        )
        self.zero_uni = University.objects.create(
            country=self.kr,
            name='Empty Korean University',
            slug='empty-korean-university',
            official_website='https://www.empty-kr.ac.kr/',
            recognition_status=University.RECOGNITION_RECOGNIZED,
            is_active=True,
        )
        UniversityAdmissionPolicy.objects.create(
            university=self.uni,
            policy_scope=UniversityAdmissionPolicy.SCOPE_DEGREE,
            policy_type=UniversityAdmissionPolicy.TYPE_BANGLADESH,
            degree_level=Course.DEGREE_MASTERS,
            applicant_country='Bangladesh',
            min_bachelor_cgpa=Decimal('3.00'),
            official_source_url='https://www.manchester-assess.ac.uk/bangladesh',
            verification_date=date.today(),
            verification_status='VERIFIED',
        )
        UniversityAdmissionPolicy.objects.create(
            university=self.uni,
            policy_scope=UniversityAdmissionPolicy.SCOPE_DEGREE,
            policy_type=UniversityAdmissionPolicy.TYPE_ENGLISH,
            degree_level=Course.DEGREE_MASTERS,
            applicant_country='International',
            min_ielts_overall=Decimal('6.5'),
            min_ielts_listening=Decimal('6.0'),
            min_ielts_reading=Decimal('6.0'),
            min_ielts_writing=Decimal('6.0'),
            min_ielts_speaking=Decimal('6.0'),
            official_source_url='https://www.manchester-assess.ac.uk/english',
            verification_date=date.today(),
            verification_status='VERIFIED',
        )
        self.c_verified_no_fee = Course.objects.create(
            university=self.uni,
            name='MSc Computer Science Verified',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language='English',
            academic_background_requirements='Honours degree in Computer Science or Software Engineering.',
            official_source_url='https://www.manchester-assess.ac.uk/cs',
            verification_date=date.today(),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )
        self.c_unknown_lang = Course.objects.create(
            university=self.uni,
            name='MSc Artificial Intelligence Unverified Language',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language='Unknown',
            academic_background_requirements='Honours degree in Computer Science.',
            official_source_url='https://www.manchester-assess.ac.uk/ai',
            verification_date=date.today(),
            is_verified=True,
            is_approved=True,
            is_active=True,
        )

    def test_independent_five_categories_missing_financial_and_teaching_lang_potential(self):
        profile = StudentProfile.objects.create(
            first_name='Tariq', last_name='BD', mobile='01712345699', email='tariq61@example.com',
            ssc_gpa=Decimal('4.80'), ssc_passing_year=2018,
            hsc_gpa=Decimal('4.70'), hsc_passing_year=2020,
            bachelor_cgpa=Decimal('3.20'), bachelor_passing_year=2024,
            bachelor_subject_raw='Computer Science and Engineering',
            bachelor_subject_normalized='Computer Science',
            ielts_overall=Decimal('6.5'),
        )
        bands = {'listening': 6.5, 'reading': 6.0, 'writing': 6.0, 'speaking': 6.5}

        # Missing financial fee/scholarship does NOT reject Verified Match when teaching language is verified
        ev_ver = evaluate_course_eligibility(profile, self.c_verified_no_fee, student_english_bands=bands)
        self.assertEqual(ev_ver['overall_status'], EligibilityResult.STATUS_ELIGIBLE)
        self.assertEqual(ev_ver['evaluation_categories']['academic']['status_color'], 'green')
        self.assertEqual(ev_ver['evaluation_categories']['english']['status_color'], 'green')
        self.assertEqual(ev_ver['evaluation_categories']['subject']['status_color'], 'green')
        self.assertEqual(ev_ver['evaluation_categories']['teaching_language']['status_color'], 'green')
        self.assertEqual(ev_ver['evaluation_categories']['financial']['status_color'], 'grey')
        self.assertEqual(ev_ver['unmet_requirements'], [])
        self.assertIn('Official international tuition fee schedule', ev_ver['missing_university_information'])
        self.assertEqual(ev_ver['missing_student_information'], [])

        # Every comparison row provides full table UI fields
        for row in ev_ver['comparisons']:
            self.assertIn(row['status_color'], ('green', 'amber', 'red', 'grey'))
            self.assertTrue(row.get('status_text'))
            self.assertTrue(row.get('reason'))
            self.assertIn('required_improvement', row)
            self.assertIn('official_source', row)

        # Unverified teaching language yields Potential Match (never Verified Match)
        ev_pot = evaluate_course_eligibility(profile, self.c_unknown_lang, student_english_bands=bands)
        self.assertEqual(ev_pot['overall_status'], EligibilityResult.STATUS_POTENTIALLY_ELIGIBLE)
        self.assertNotEqual(ev_pot['overall_status'], EligibilityResult.STATUS_ELIGIBLE)
        self.assertIn('Verified teaching language', ev_pot['missing_university_information'])

    def test_kr_ca_tuition_table_parser_and_unified_metrics(self):
        from core.services.policy_engine import extract_tuition_policies_from_text, get_phase5_policy_metrics

        ajou_txt = (
            'Estimated Cost for International Students\n'
            'Undergraduate Tuition and Fees table\nCost\nNote\nTuition\n$3,748 ~ $4,916\nTuition per semester\n'
        )
        ajou_pols = extract_tuition_policies_from_text(
            ajou_txt, source_url='https://www.ajou.ac.kr/iadmissions_en/undergraduate/tuition.do', default_currency='KRW'
        )
        self.assertTrue(ajou_pols)
        self.assertEqual(ajou_pols[0]['tuition_currency'], 'USD')
        self.assertEqual(ajou_pols[0]['tuition_semester_fee'], Decimal('3748'))

        jnu_txt = 'Undergraduates\nCollege\nTuition Fee (KRW / Per Semester)\nEngineering\n2,370,000\n'
        jnu_pols = extract_tuition_policies_from_text(
            jnu_txt, source_url='https://global.jnu.ac.kr/Academics/Resources/Tuition', default_currency='KRW'
        )
        self.assertTrue(jnu_pols)
        self.assertEqual(jnu_pols[0]['tuition_currency'], 'KRW')
        self.assertEqual(jnu_pols[0]['tuition_semester_fee'], Decimal('2370000'))

        m = get_phase5_policy_metrics()
        self.assertEqual(
            m['universities_with_courses'] + m['universities_without_courses'],
            m['total_active_universities'],
        )
        self.assertEqual(m['universities_without_courses'], m['zero_course_audit']['total_zero_course_universities'])

    def test_summary_universities_and_course_detail_api_consistency(self):
        client = Client()
        client.post('/profile/save/?slim=1', {
            'first_name': 'ApiCheck', 'last_name': 'Student', 'mobile': '01722223333', 'email': 'apicheck@example.com',
            'ssc_gpa': '4.80', 'ssc_passing_year': '2018',
            'hsc_gpa': '4.70', 'hsc_passing_year': '2020',
            'bachelor_cgpa': '3.20', 'bachelor_passing_year': '2024',
            'bachelor_subject': 'Computer Science and Engineering',
            'ielts_overall': '6.5',
        })
        sum_data = client.get('/api/recommendations/summary/').json()
        self.assertTrue(sum_data['ok'])
        uk_row = next(r for r in sum_data['countries'] if r['id'] == 'United Kingdom')
        self.assertEqual(uk_row['potential_courses'] + uk_row['profile_incomplete_courses'], 2)

        uni_data = client.get('/api/universities/?country=united-kingdom&q=Manchester%20Assessment').json()
        self.assertGreaterEqual(uni_data['total_count'], 1)
        self.assertTrue(any(u.get('id') == 'manchester-assessment-university' for u in uni_data['results']))

        course_data = client.get(f'/api/courses/{self.c_unknown_lang.pk}/').json()
        ev = course_data['course']['eligibility']
        self.assertIn('evaluation_categories', ev)
        self.assertIn('missing_student_information', ev)
        self.assertIn('missing_university_information', ev)


class Phase7BPreviewIsolationTests(TestCase):
    def test_vercel_preview_fails_closed_without_distinct_staging_url(self):
        import importlib
        import os
        import studypath_project.settings as sp_settings

        base_keys = (
            'VERCEL', 'VERCEL_ENV', 'DJANGO_SECRET_KEY', 'DATABASE_URL', 'POSTGRES_URL',
            'STAGING_PREVIEW_DATABASE_URL', 'STAGING_DATABASE_URL', 'STUDYPATH_USE_STAGING_DB',
            'STUDYPATH_STAGING_DB_NAME',
        )
        saved = {k: os.environ.get(k) for k in base_keys}
        try:
            for k in base_keys:
                os.environ.pop(k, None)

            # 1) Preview without staging URL must fail closed rather than use production DATABASE_URL
            os.environ.update({
                'VERCEL': '1',
                'VERCEL_ENV': 'preview',
                'DJANGO_SECRET_KEY': 'test-preview-secret',
                'DATABASE_URL': 'postgresql://prod_u:prod_p@prod-host/neondb?sslmode=require',
            })
            with self.assertRaises(RuntimeError):
                importlib.reload(sp_settings)

            # 2) Preview with staging URL equal to production URL must fail closed
            os.environ['STAGING_PREVIEW_DATABASE_URL'] = 'postgresql://prod_u:prod_p@prod-host/neondb?sslmode=require'
            with self.assertRaises(RuntimeError):
                importlib.reload(sp_settings)

            # 3) Preview with isolated staging URL selects preview-postgres & staging DB name
            os.environ['STAGING_PREVIEW_DATABASE_URL'] = 'postgresql://stage_u:stage_p@stage-host/neondb?sslmode=require'
            os.environ['STUDYPATH_STAGING_DB_NAME'] = 'studypath_rehearsal_empty'
            importlib.reload(sp_settings)
            self.assertEqual(sp_settings.STUDYPATH_ENV_LABEL, 'preview-postgres')
            self.assertEqual(sp_settings.DATABASES['default']['NAME'], 'studypath_rehearsal_empty')
            self.assertEqual(sp_settings.DATABASES['default']['HOST'], 'stage-host')
        finally:
            for k, val in saved.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val
            importlib.reload(sp_settings)













