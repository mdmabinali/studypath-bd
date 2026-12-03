from django.test import TestCase
from django.urls import reverse


class HomeViewTests(TestCase):
    """Smoke tests for the Phase 1 Django prototype view."""

    def test_home_page_loads_and_includes_refined_prototype_screens(self):
        response = self.client.get(reverse('core:home'))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'core/index.html')
        self.assertContains(response, 'core/css/styles.css')
        self.assertContains(response, 'core/js/app.js')

        for marker in (
            'id="home"',
            'hero-complete',
            'id="profileAccess"',
            'id="form"',
            'edit-context',
            'id="firstName"',
            'id="lastName"',
            'ielts-final',
            'id="formSubmitBtn"',
            'Explore Opportunities',
            'id="success"',
            'id="countries"',
            'destination-title',
            'destination-highlight',
            'id="universities"',
            'id="universityLevelNote"',
            'id="universityDetail"',
            'id="courseLevelNote"',
            'id="courseDetail"',
            'id="auto"',
        ):
            self.assertContains(response, marker)
