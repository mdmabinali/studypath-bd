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
    default_http_fetcher,
    resolve_field_policy,
    run_university_discovery_sync,
    validate_public_https_url,
)
from .csv_import import execute_csv_import, validate_csv_import
from .models import (
    ApprovedCourseChange,
    Country,
    Course,
    CourseChangeHistory,
    CourseFieldChange,
    CourseSyncDraft,
    FailedWebsiteCheck,
    FieldSyncPolicy,
    LockedFieldPolicy,
    POLICY_AUTO_UPDATE,
    POLICY_LOCKED,
    POLICY_REQUIRE_APPROVAL,
    PendingCourseChange,
    RejectedCourseChange,
    RequirementTemplate,
    SourceCheckLog,
    SourceSyncRun,
    StudentProfile,
    SyncSettings,
    University,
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
        self.assertContains(home_res, 'UNSW Sydney')
        self.assertContains(home_res, 'Bachelor of Engineering (Honours)')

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

        # Wrong file extension (.xlsx)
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
        self.assertContains(res_xlsx, 'Please upload a .csv file')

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
