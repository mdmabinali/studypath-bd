from unittest.mock import patch
from django.core.management.base import CommandError
from django.test import TestCase
from core.models import Course, Country, University, CourseChangeHistory, POLICY_LOCKED
from core.course_discovery import _extract_courses_from_listing_page, classify_degree_level
from core.management.commands.audit_course_faqs import quarantine, candidates

URL = 'https://www.flinders.edu.au/study/business/master-business-administration'
BAD = ['Am I eligible to study an MBA at Flinders? keyboard_arrow_up',
       'How much does it cost to study an MBA at Flinders?keyboard_arrow_down',
       'Is an MBA worth it? keyboard_arrow_up',
       'Why isn’t the MBA 100% online? expand_more',
       'MBA Specialisations', 'MBA Mentoring Program']


class TestCourseFAQs(TestCase):
    def test_degrees(self):
        for name in BAD + ['How do I apply for a Bachelor of Science?', 'MBA FAQs']:
            self.assertIsNone(classify_degree_level(name, URL)[0], name)
        for name in ['MBA Industry Focused', 'MBA Future Business',
                     'Master of Business Administration (MBA)', 'Data Science MSc']:
            self.assertEqual(classify_degree_level(name, URL)[0], 'masters', name)
        self.assertEqual(classify_degree_level('Bachelor of Science', URL)[0], 'bachelors')

    def test_listing(self):
        html = ''.join(f'<a href="/study/{i}">{name}</a>' for i, name in enumerate(BAD))
        html += '<a aria-expanded="false" href="#faq">MBA Advice</a>'
        html += '<a href="/study/future">MBA Future Business<span>keyboard_arrow_up</span></a>'
        html += '<a href="/study/industry">MBA Industry Focused</a>'
        self.assertEqual([x['name'] for x in _extract_courses_from_listing_page(html, URL)],
                         ['MBA Future Business', 'MBA Industry Focused'])

    def test_cleanup(self):
        country, _ = Country.objects.get_or_create(name='Australia', defaults={'slug': 'australia'})
        uni, _ = University.objects.get_or_create(
            slug='flinders-faq-test',
            defaults={'name': 'Flinders University FAQ Test', 'country': country},
        )
        for title in BAD + ['MBA Future Business', 'MBA Industry Focused']:
            Course.objects.create(university=uni, name=title, degree_level='masters', official_source_url=URL)
        uni_ids = set(Course.objects.filter(university=uni).values_list('pk', flat=True))
        ids = [pk for pk, _, _ in candidates() if pk in uni_ids]
        self.assertEqual(len(ids), 6)
        with self.assertRaises(CommandError):
            quarantine(ids + [Course.objects.get(university=uni, name='MBA Future Business').pk])
        self.assertEqual(Course.objects.filter(university=uni, is_approved=True).count(), 8)
        Course.objects.filter(pk=ids[0]).update(sync_update_policy=POLICY_LOCKED)
        with self.assertRaises(CommandError):
            quarantine(ids)
        Course.objects.filter(pk=ids[0]).update(sync_update_policy='')
        with patch('core.views.invalidate_public_catalog_cache') as invalidate:
            with self.captureOnCommitCallbacks(execute=True):
                quarantine(ids)
            invalidate.assert_called_once()
            quarantine(ids)
        self.assertEqual(CourseChangeHistory.objects.filter(university=uni).count(), 6)
        self.assertEqual(Course.objects.filter(university=uni, is_approved=True).count(), 2)
        self.assertEqual(Course.objects.filter(university=uni).count(), 8)
        self.assertEqual([pk for pk, _, _ in candidates() if pk in uni_ids], [])

    def test_faq_schema_accordion_csv_rescan_portal_and_logo_surface(self):
        from core.course_discovery import extract_course_from_html, run_university_discovery_sync, approve_sync_drafts, FetchResult
        from core.csv_import import validate_csv_import
        from core.models import CourseSyncDraft
        from core.views import _applicable_application_portal_url, _resolve_logo_surface

        # 1. FAQPage JSON-LD excluded, while valid accordion-based program catalog preserves real awards
        faq_html = (
            '<html><head>'
            '<script type="application/ld+json">{"@context":"https://schema.org","@type":"FAQPage","mainEntity":[{"@type":"Question","name":"Is an MBA worth it?"}]}</script>'
            '</head><body><h1>Is an MBA worth it?</h1></body></html>'
        )
        extracted, reason, _ = extract_course_from_html(faq_html, URL)
        self.assertIsNone(extracted)
        self.assertIn('FAQ', reason)

        accordion_html = (
            '<div class="faq-block" itemtype="https://schema.org/FAQPage">'
            '  <a href="/study/faq1" aria-controls="q1">Am I eligible to study an MBA at Flinders? keyboard_arrow_up</a>'
            '  <a href="/study/alumni" aria-expanded="false">Cameron Reed, BA (Hons) Film ALUMNI</a>'
            '</div>'
            '<div class="accordion-catalog">'
            '  <a href="/study/future-bus">MBA Future Business <span>expand_more</span></a>'
            '  <a href="/study/mba-spec">Master of Business Administration</a>'
            '</div>'
        )
        found = [row['name'] for row in _extract_courses_from_listing_page(accordion_html, URL)]
        self.assertEqual(found, ['MBA Future Business', 'Master of Business Administration'])

        # 2. CSV import rejects non-program FAQ/CTA entries
        country, _ = Country.objects.get_or_create(name='Australia', defaults={'slug': 'australia'})
        uni, _ = University.objects.get_or_create(
            slug='flinders-guard-test',
            defaults={'name': 'Flinders Guard Test', 'country': country, 'official_website': 'https://www.flinders.edu.au/'},
        )
        csv_bad = "course_name,degree_level,official_source_url\nIs an MBA worth it? keyboard_arrow_up,Master's,https://www.flinders.edu.au/study/mba\n"
        prev = validate_csv_import(csv_bad, uni)
        self.assertFalse(prev['can_import'])
        self.assertTrue(prev['rows'][0]['errors'])

        # 3. Quarantined course stays quarantined across re-crawls and bulk draft approval
        q_course = Course.objects.create(
            university=uni,
            name='MBA Mentoring Program',
            degree_level='masters',
            official_source_url='https://www.flinders.edu.au/study/business/mba-mentoring-program',
            is_approved=True,
            is_active=True,
        )
        quarantine([q_course.pk])
        q_course.refresh_from_db()
        self.assertFalse(q_course.is_approved)
        draft = CourseSyncDraft.objects.create(
            university=uni, target_course=q_course, name=q_course.name, degree_level='masters',
            official_source_url=q_course.official_source_url, status=CourseSyncDraft.STATUS_PENDING,
        )
        self.assertEqual(approve_sync_drafts(CourseSyncDraft.objects.filter(pk=draft.pk), reviewer=None), 0)
        q_course.refresh_from_db()
        self.assertFalse(q_course.is_approved)

        # Direct detail API 404s quarantined course
        self.assertEqual(self.client.get(f'/api/courses/{q_course.pk}/').status_code, 404)

        # Second crawler scan never re-adds FAQ / Mentoring cards
        pages = {
            'https://www.flinders.edu.au/study/courses': FetchResult(
                url='https://www.flinders.edu.au/study/courses',
                status=200,
                body=accordion_html,
            ),
            'https://www.flinders.edu.au/study/future-bus': FetchResult(
                url='https://www.flinders.edu.au/study/future-bus',
                status=200,
                body='<html><h1>MBA Future Business</h1><p>Duration: 2 years</p></html>',
            ),
            'https://www.flinders.edu.au/study/mba-spec': FetchResult(
                url='https://www.flinders.edu.au/study/mba-spec',
                status=200,
                body='<html><h1>Master of Business Administration</h1><p>Duration: 2 years</p></html>',
            ),
        }
        run_university_discovery_sync(uni, fetcher=lambda u: pages.get(u, FetchResult(url=u, status=404)), max_pages=10, request_delay=0.0)
        self.assertFalse(Course.objects.filter(university=uni, name__icontains='Mentoring', is_approved=True).exists())
        self.assertFalse(Course.objects.filter(university=uni, name__icontains='eligible', is_approved=True).exists())

        # 4. Flinders honours-only portal suppressed on Master's, valid portal kept; white logos -> dark surface
        self.assertEqual(_applicable_application_portal_url('https://www.flinders.edu.au/study/apply/honours', degree_level='masters'), '')
        self.assertEqual(_applicable_application_portal_url('https://www.flinders.edu.au/study/apply/honours', degree_level='bachelors', course_name='Bachelor of Science (Honours)'), 'https://www.flinders.edu.au/study/apply/honours')
        self.assertEqual(
            _resolve_logo_surface('/static/core/logos/flinders-university.svg', 'https://www.flinders.edu.au/content/dam/images/60th/flinders-60th-white-header.svg'),
            'dark',
        )
        self.assertEqual(
            _resolve_logo_surface('/static/core/logos/queen-mary-university-of-london.png', 'https://www.qmul.ac.uk/Queen-Mary_RGB_White.png'),
            'dark',
        )

    def test_phase7d_korean_nav_filter_title_metadata_and_personalized_cache_isolation(self):
        from decimal import Decimal
        from core.course_title_rules import clean_program_title, extract_title_embedded_metadata, non_program_reason
        from core.models import StudentProfile
        from core.views import _profile_cache_token

        # Korean nav/menu/dormitory/notice blocked; genuine Korean/English majors preserved
        self.assertTrue(non_program_reason('모바일 메뉴 닫기 (Undergraduate Major)'))
        self.assertTrue(non_program_reason('백석학사(기숙사)', 'http://dormitory.bu.ac.kr/'))
        self.assertTrue(non_program_reason('Close menu (Graduate Major)'))
        self.assertTrue(non_program_reason("Master's and"))
        self.assertEqual(non_program_reason('Department of Architecture (Graduate Major)', 'https://www.hongik.ac.kr/en/academics/intro-graduate-school.do?mode=view&deptCd=AB2150&depth=2'), '')
        self.assertEqual(non_program_reason('MBA Future Business', 'https://www.flinders.edu.au/study/courses/master-business-administration-future-business'), '')

        # Southampton / Surrey / Sussex title repair + metadata extraction
        soton = 'BA Ancient History and History with Year Abroad Typical offer: ABB UCAS course code: V1V1 Duration: 4 years'
        self.assertEqual(clean_program_title(soton), 'BA Ancient History and History with Year Abroad')
        self.assertEqual(extract_title_embedded_metadata(soton)['program_code'], 'V1V1')
        self.assertEqual(extract_title_embedded_metadata(soton)['duration'], '4 years')

        surrey = 'AI for Translation and Interpreting Studies MSc | start date: September 2027 | study mode: Full-time | typical offer: 2:2 minimum'
        self.assertEqual(clean_program_title(surrey), 'AI for Translation and Interpreting Studies MSc')
        self.assertEqual(extract_title_embedded_metadata(surrey)['intake'], 'September 2027')
        self.assertEqual(extract_title_embedded_metadata(surrey)['study_mode'], 'Full-time')
        self.assertEqual(clean_program_title('Accounting and FinanceBSc (Hons)'), 'Accounting and Finance BSc (Hons)')

        # Per-user cache isolation headers and tokens
        p1 = StudentProfile.objects.create(
            first_name='A', last_name='One', mobile='01711111111', email='a1@example.com',
            ssc_gpa=Decimal('5.00'), ssc_passing_year=2020, hsc_gpa=Decimal('5.00'), hsc_passing_year=2022,
        )
        p2 = StudentProfile.objects.create(
            first_name='B', last_name='Two', mobile='01722222222', email='b2@example.com',
            ssc_gpa=Decimal('4.50'), ssc_passing_year=2020, hsc_gpa=Decimal('4.50'), hsc_passing_year=2022,
        )
        self.assertNotEqual(_profile_cache_token(p1), _profile_cache_token(p2))
        self.assertNotEqual(_profile_cache_token(p1), _profile_cache_token(None))
        resp = self.client.get('/api/recommendations/summary/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Cookie', resp.get('Vary', ''))
        self.assertIn('no-store', resp.get('Cache-Control', ''))

    def test_study_path_7e3_visibility_inherited_fees_cityu_and_guelph(self):
        from datetime import date
        from decimal import Decimal
        from django.test import override_settings
        from core.models import (
            Country,
            Course,
            StudentProfile,
            University,
            UniversityAdmissionPolicy,
        )
        from core.views import invalidate_public_catalog_cache

        invalidate_public_catalog_cache()
        countries = {}
        for idx, (cname, cslug) in enumerate([
            ('Australia', 'australia'),
            ('United Kingdom', 'united-kingdom'),
            ('Canada', 'canada'),
            ('New Zealand', 'new-zealand'),
            ('Malaysia', 'malaysia'),
            ('South Korea', 'south-korea'),
        ], start=1):
            countries[cslug], _ = Country.objects.get_or_create(
                slug=cslug,
                defaults={'name': cname, 'display_order': idx, 'is_active': True},
            )

        ca = countries['canada']
        cityu = University.objects.create(
            country=ca,
            name='CityU Seattle Canada Test',
            slug='cityu-seattle-canada-test',
            official_website='https://cityuniversity.ca/',
            is_active=True,
        )
        Course.objects.create(
            university=cityu,
            name='Master of Counselling',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language='Unknown',
            is_active=True,
            is_approved=True,
        )

        guelph = University.objects.create(
            country=ca,
            name='Guelph MEng Visibility Test',
            slug='guelph-meng-visibility-test',
            official_website='https://www.uoguelph.ca/',
            is_active=True,
        )
        UniversityAdmissionPolicy.objects.create(
            university=guelph,
            policy_scope=UniversityAdmissionPolicy.SCOPE_DEGREE,
            policy_type=UniversityAdmissionPolicy.TYPE_TUITION,
            degree_level=Course.DEGREE_MASTERS,
            tuition_annual_fee=Decimal('21500.00'),
            tuition_semester_fee=Decimal('7150.00'),
            tuition_total_fee=Decimal('43000.00'),
            tuition_currency='CAD',
            min_ielts_overall=Decimal('6.5'),
            min_ielts_listening=Decimal('6.0'),
            min_ielts_reading=Decimal('6.0'),
            min_ielts_writing=Decimal('6.0'),
            min_ielts_speaking=Decimal('6.0'),
            verification_status='VERIFIED',
            verification_date=date(2026, 6, 1),
            is_active=True,
        )
        Course.objects.create(
            university=guelph,
            name='Master of Engineering (M.Eng.)',
            degree_level=Course.DEGREE_MASTERS,
            teaching_language='Unknown',
            application_fee='CAD 100',
            is_active=True,
            is_approved=True,
        )
        Course.objects.create(
            university=guelph,
            name='Zero Tuition Program Test',
            degree_level=Course.DEGREE_MASTERS,
            tuition_fee=Decimal('0.00'),
            currency='CAD',
            application_fee='CAD 50',
            is_active=True,
            is_approved=True,
        )

        # Ensure all 6 countries have an active Bachelor's and Master's program for summary/filter tests
        for cslug, country_obj in countries.items():
            if cslug == 'canada':
                u_extra = guelph
            else:
                u_extra, _ = University.objects.get_or_create(
                    slug=f'uni-{cslug}-7e3',
                    defaults={
                        'country': country_obj,
                        'name': f'{country_obj.name} University 7E3',
                        'official_website': f'https://example.{cslug}.edu/',
                        'is_active': True,
                    },
                )
            Course.objects.create(
                university=u_extra,
                name=f'Bachelor of Computer Science ({cslug})',
                degree_level=Course.DEGREE_BACHELORS,
                is_active=True,
                is_approved=True,
            )
            Course.objects.create(
                university=u_extra,
                name=f'Master of Data Science ({cslug})',
                degree_level=Course.DEGREE_MASTERS,
                is_active=True,
                is_approved=True,
            )

        invalidate_public_catalog_cache()

        # 1. Synthetic CSE Bachelor profile: CityU (Masters only) excluded with 200 empty list
        save_bach = self.client.post(
            '/api/profile/',
            {
                'first_name': 'Nadia',
                'last_name': 'CSEBach',
                'mobile': '01711223344',
                'email': 'nadia.bach7e3@example.com',
                'ssc_gpa': '5.00',
                'ssc_passing_year': '2022',
                'hsc_gpa': '5.00',
                'hsc_passing_year': '2024',
                'ielts_overall': '8.0',
            },
        )
        self.assertEqual(save_bach.status_code, 200)

        r_cityu_bach = self.client.get('/api/universities/?country=canada&q=CityU')
        self.assertEqual(r_cityu_bach.status_code, 200)
        self.assertEqual(r_cityu_bach.json()['total_count'], 0)
        self.assertEqual(r_cityu_bach.json()['results'], [])

        r_cityu_courses_bach = self.client.get('/api/universities/cityu-seattle-canada-test/courses/')
        self.assertEqual(r_cityu_courses_bach.status_code, 200)
        self.assertEqual(r_cityu_courses_bach.json()['total_count'], 0)
        self.assertEqual(r_cityu_courses_bach.json()['courses'], [])

        r_sum_bach = self.client.get('/api/recommendations/summary/')
        self.assertEqual(r_sum_bach.status_code, 200)
        self.assertEqual(r_sum_bach.json()['study_level'], Course.DEGREE_BACHELORS)
        self.assertEqual(len(r_sum_bach.json()['countries']), 6)

        ca_sum_bach = next(c for c in r_sum_bach.json()['countries'] if c['slug'] == 'canada')

        # 2. Switch profile to CSE Master with IELTS 8.0 and no bands
        save_mast = self.client.post(
            '/api/profile/',
            {
                'first_name': 'Nadia',
                'last_name': 'CSEMast',
                'mobile': '01711223344',
                'email': 'nadia.bach7e3@example.com',
                'ssc_gpa': '5.00',
                'ssc_passing_year': '2018',
                'hsc_gpa': '5.00',
                'hsc_passing_year': '2020',
                'bachelor_cgpa': '3.55',
                'bachelor_passing_year': '2024',
                'bachelor_subject_raw': 'Computer Science',
                'ielts_overall': '8.0',
            },
        )
        self.assertEqual(save_mast.status_code, 200)

        r_sum_mast = self.client.get('/api/recommendations/summary/')
        self.assertEqual(r_sum_mast.status_code, 200)
        self.assertEqual(r_sum_mast.json()['study_level'], Course.DEGREE_MASTERS)
        ca_sum = next(c for c in r_sum_mast.json()['countries'] if c['slug'] == 'canada')
        self.assertGreaterEqual(ca_sum['universities_count'], 2)
        self.assertGreater(ca_sum['universities_count'], ca_sum_bach['universities_count'] - 1)

        # Partial CityU Master's course retained consistently across list & courses API
        r_cityu_mast = self.client.get('/api/universities/?country=canada&q=CityU')
        self.assertEqual(r_cityu_mast.status_code, 200)
        self.assertEqual(r_cityu_mast.json()['total_count'], 1)
        self.assertEqual(r_cityu_mast.json()['results'][0]['relevant_courses_count'], 1)

        r_cityu_courses_mast = self.client.get('/api/universities/cityu-seattle-canada-test/courses/')
        self.assertEqual(r_cityu_courses_mast.status_code, 200)
        self.assertEqual(r_cityu_courses_mast.json()['total_count'], 1)
        self.assertEqual(r_cityu_courses_mast.json()['courses'][0]['name'], 'Master of Counselling')

        # Pagination on Canada Master's list (page_size=1)
        p1 = self.client.get('/api/universities/?country=canada&page=1&page_size=1').json()
        p2 = self.client.get('/api/universities/?country=canada&page=2&page_size=1').json()
        self.assertGreaterEqual(p1['total_pages'], 2)
        self.assertTrue(p1['has_next'])
        self.assertTrue(p2['has_prev'])
        self.assertNotEqual(p1['results'][0]['id'], p2['results'][0]['id'])

        # Guelph inherited annual/semester/total fees (Decimal serialized) + IELTS bands preserved
        r_guelph = self.client.get('/api/universities/guelph-meng-visibility-test/courses/')
        self.assertEqual(r_guelph.status_code, 200)
        by_name = {c['name']: c for c in r_guelph.json()['courses']}
        meng = by_name['Master of Engineering (M.Eng.)']
        self.assertEqual(meng['tuition_fee'], '21,500.00')
        self.assertEqual(meng['semester_tuition_fee'], '7,150.00')
        self.assertEqual(meng['total_program_fee'], '43,000.00')
        self.assertEqual(meng['currency'], 'CAD')
        self.assertEqual(meng['application_fee'], 'CAD 100')
        comp_map = {row['label']: row for row in meng['eligibility']['comparisons']}
        overall_key = next(k for k in comp_map if k.startswith('IELTS Overall'))
        bands_key = next(k for k in comp_map if k.startswith('IELTS Band Minimums'))
        self.assertEqual(comp_map[overall_key]['required'], '6.5')
        self.assertEqual(comp_map[overall_key]['status_text'], 'Satisfied')
        self.assertIn('6.0', comp_map[bands_key]['required'])

        zero_course = by_name['Zero Tuition Program Test']
        self.assertEqual(zero_course['tuition_fee'], '0.00')
        self.assertEqual(zero_course['application_fee'], 'CAD 50')

        # 503 requires retry, then succeeds cleanly
        with override_settings(DEBUG=True):
            r_503 = self.client.get('/api/universities/guelph-meng-visibility-test/courses/?q=__qa_sim_503')
            self.assertEqual(r_503.status_code, 503)
            r_retry = self.client.get('/api/universities/guelph-meng-visibility-test/courses/?q=__qa_sim_503')
            self.assertEqual(r_retry.status_code, 200)
            self.assertGreaterEqual(r_retry.json()['total_count'], 1)

    def test_phase8a_tuition_scope_zero_campus_degree_and_policy_priority(self):
        from datetime import date
        from decimal import Decimal
        from core.models import (
            Campus,
            Country,
            Course,
            University,
            UniversityAdmissionPolicy,
        )
        from core.services.policy_engine import (
            get_phase5_policy_metrics,
            resolve_effective_course_policies,
            tuition_coverage_kind,
        )

        country, _ = Country.objects.get_or_create(
            slug='australia',
            defaults={'name': 'Australia', 'display_order': 1, 'is_active': True},
        )
        uni = University.objects.create(
            country=country,
            name='Scope Test University',
            slug='scope-test-university-8a',
            official_website='https://scope.example.edu/',
            is_active=True,
        )
        north_campus = Campus.objects.create(university=uni, name='North Campus', city='Sydney', is_main=True)

        # Policies across scopes + explicit zero + Bangladesh priority
        p_uni = UniversityAdmissionPolicy.objects.create(
            university=uni,
            policy_scope=UniversityAdmissionPolicy.SCOPE_UNIVERSITY,
            policy_type=UniversityAdmissionPolicy.TYPE_TUITION,
            degree_level=Course.DEGREE_MASTERS,
            tuition_annual_fee=Decimal('40000.00'),
            tuition_currency='AUD',
            verification_status='VERIFIED',
            verification_date=date(2026, 7, 1),
            is_active=True,
        )
        p_deg_bd = UniversityAdmissionPolicy.objects.create(
            university=uni,
            policy_scope=UniversityAdmissionPolicy.SCOPE_DEGREE,
            policy_type=UniversityAdmissionPolicy.TYPE_ENGLISH,
            degree_level=Course.DEGREE_MASTERS,
            applicant_country='Bangladesh',
            min_ielts_overall=Decimal('6.5'),
            tuition_annual_fee=Decimal('38000.00'),
            tuition_currency='AUD',
            verification_status='VERIFIED',
            is_active=True,
        )
        p_campus = UniversityAdmissionPolicy.objects.create(
            university=uni,
            campus=north_campus,
            policy_scope=UniversityAdmissionPolicy.SCOPE_CAMPUS,
            policy_type=UniversityAdmissionPolicy.TYPE_ENGLISH,
            degree_level=Course.DEGREE_MASTERS,
            min_ielts_overall=Decimal('7.0'),
            min_hsc_gpa=Decimal('4.50'),
            teaching_language='English',
            tuition_annual_fee=Decimal('0.00'),
            tuition_currency='AUD',
            verification_status='VERIFIED',
            is_active=True,
        )
        p_fac = UniversityAdmissionPolicy.objects.create(
            university=uni,
            policy_scope=UniversityAdmissionPolicy.SCOPE_FACULTY,
            policy_type=UniversityAdmissionPolicy.TYPE_TUITION,
            degree_level=Course.DEGREE_MASTERS,
            faculty_name='Engineering',
            tuition_annual_fee=Decimal('35000.00'),
            tuition_currency='AUD',
            verification_status='VERIFIED',
            is_active=True,
        )

        # 1. Empty campus must NEVER match SCOPE_CAMPUS (for any policy type); falls back to degree policy
        c_empty_campus = Course.objects.create(
            university=uni,
            name='Master of Arts Empty Campus',
            degree_level=Course.DEGREE_MASTERS,
            campus='',
            faculty_department='Humanities',
            is_active=True,
            is_approved=True,
        )
        res_empty = resolve_effective_course_policies(c_empty_campus)
        self.assertEqual(res_empty['tuition_annual_fee'], Decimal('38000.00'))
        self.assertEqual(res_empty['min_ielts_overall'], Decimal('6.5'))
        self.assertIsNone(res_empty['min_hsc_gpa'])
        self.assertEqual(tuition_coverage_kind(c_empty_campus, [p_campus]), 'missing')
        self.assertEqual(tuition_coverage_kind(c_empty_campus, [p_uni]), 'inherited')

        # 2. North Campus course with Humanities faculty matches p_campus (explicit 0.00 wins over p_deg/p_uni!)
        c_north = Course.objects.create(
            university=uni,
            name='Master of Media North Campus',
            degree_level=Course.DEGREE_MASTERS,
            campus='North Campus',
            faculty_department='Humanities',
            is_active=True,
            is_approved=True,
        )
        res_north = resolve_effective_course_policies(c_north)
        self.assertEqual(res_north['tuition_annual_fee'], Decimal('0.00'))
        self.assertEqual(res_north['min_ielts_overall'], Decimal('7.0'))
        self.assertEqual(res_north['teaching_language'], 'English')
        self.assertEqual(tuition_coverage_kind(c_north, [p_campus]), 'inherited')

        # 3. Faculty/Department beats Campus priority (Engineering + North Campus -> 35000 from faculty beats 0 from campus)
        c_fac = Course.objects.create(
            university=uni,
            name='Master of Software Engineering',
            degree_level=Course.DEGREE_MASTERS,
            campus='North Campus',
            faculty_department='Faculty of Engineering',
            is_active=True,
            is_approved=True,
        )
        res_fac = resolve_effective_course_policies(c_fac)
        self.assertEqual(res_fac['tuition_annual_fee'], Decimal('35000.00'))

        # 4. Direct explicit zero on Course beats every policy
        c_direct_zero = Course.objects.create(
            university=uni,
            name='Master of Stipend Research',
            degree_level=Course.DEGREE_MASTERS,
            campus='North Campus',
            faculty_department='Faculty of Engineering',
            tuition_fee=Decimal('0.00'),
            currency='AUD',
            is_active=True,
            is_approved=True,
        )
        res_direct_zero = resolve_effective_course_policies(c_direct_zero)
        self.assertEqual(res_direct_zero['tuition_annual_fee'], Decimal('0.00'))
        self.assertEqual(tuition_coverage_kind(c_direct_zero, [p_fac]), 'direct')

        # 5. Degree mismatch excluded completely; direct semester/total zero counts as direct
        c_bach = Course.objects.create(
            university=uni,
            name='Bachelor of Engineering 8A',
            degree_level=Course.DEGREE_BACHELORS,
            campus='North Campus',
            faculty_department='Faculty of Engineering',
            is_active=True,
            is_approved=True,
        )
        res_bach = resolve_effective_course_policies(c_bach)
        self.assertIsNone(res_bach['tuition_annual_fee'])
        self.assertEqual(tuition_coverage_kind(c_bach, [p_uni, p_deg_bd, p_campus, p_fac]), 'missing')

        c_sem_zero = Course.objects.create(
            university=uni,
            name='Bachelor Semester Zero Test',
            degree_level=Course.DEGREE_BACHELORS,
            semester_tuition_fee=Decimal('0.00'),
            is_active=True,
            is_approved=True,
        )
        self.assertEqual(tuition_coverage_kind(c_sem_zero, []), 'direct')

        # Aggregate metrics check: campus-only policy must not count unrelated South Campus university courses
        uni_iso = University.objects.create(
            country=country,
            name='Isolated Campus Metric Uni',
            slug='isolated-campus-metric-uni',
            official_website='https://isolated.example.edu/',
            is_active=True,
        )
        iso_north = Campus.objects.create(university=uni_iso, name='North Hub', city='Perth', is_main=True)
        UniversityAdmissionPolicy.objects.create(
            university=uni_iso,
            campus=iso_north,
            policy_scope=UniversityAdmissionPolicy.SCOPE_CAMPUS,
            policy_type=UniversityAdmissionPolicy.TYPE_TUITION,
            degree_level=Course.DEGREE_MASTERS,
            tuition_annual_fee=Decimal('22000.00'),
            tuition_currency='AUD',
            verification_status='VERIFIED',
            is_active=True,
        )
        c_iso_match = Course.objects.create(
            university=uni_iso, name='Master North Only', degree_level=Course.DEGREE_MASTERS,
            campus='North Hub', is_active=True, is_approved=True,
        )
        m_mid = get_phase5_policy_metrics()
        c_iso_empty = Course.objects.create(
            university=uni_iso, name='Master Unassigned Campus', degree_level=Course.DEGREE_MASTERS,
            campus='', is_active=True, is_approved=True,
        )
        self.assertEqual(tuition_coverage_kind(c_iso_match, list(uni_iso.admission_policies.all())), 'inherited')
        self.assertEqual(tuition_coverage_kind(c_iso_empty, list(uni_iso.admission_policies.all())), 'missing')
        m_after = get_phase5_policy_metrics()
        # Empty campus course must NOT increase inherited_tuition_covered
        self.assertEqual(m_after['inherited_tuition_covered'], m_mid['inherited_tuition_covered'])
        self.assertEqual(m_after['verified_tuition_covered'], m_mid['verified_tuition_covered'])
        self.assertGreaterEqual(m_after['verified_tuition_covered'], 2)
        self.assertGreaterEqual(m_after['inherited_tuition_covered'], 4)
