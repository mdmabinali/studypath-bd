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
