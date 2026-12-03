from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse

from .models import Country, Course, StudentProfile, University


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
                'is_active': 'on',
            },
        )
        self.assertEqual(add_course_res.status_code, 302)
        self.assertTrue(Course.objects.filter(university=mcgill, name='MSc Computer Science').exists())
