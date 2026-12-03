from django.db import migrations


DEMO_COUNTRIES = [
    {
        'name': 'Australia',
        'slug': 'australia',
        'display_name': '',
        'flag_emoji': '🇦🇺',
        'display_order': 1,
    },
    {
        'name': 'United Kingdom',
        'slug': 'united-kingdom',
        'display_name': 'UK',
        'flag_emoji': '🇬🇧',
        'display_order': 2,
    },
    {
        'name': 'Canada',
        'slug': 'canada',
        'display_name': '',
        'flag_emoji': '🇨🇦',
        'display_order': 3,
    },
    {
        'name': 'New Zealand',
        'slug': 'new-zealand',
        'display_name': '',
        'flag_emoji': '🇳🇿',
        'display_order': 4,
    },
    {
        'name': 'Malaysia',
        'slug': 'malaysia',
        'display_name': '',
        'flag_emoji': '🇲🇾',
        'display_order': 5,
    },
    {
        'name': 'South Korea',
        'slug': 'south-korea',
        'display_name': '',
        'flag_emoji': '🇰🇷',
        'display_order': 6,
    },
]

DEMO_UNIVERSITIES = [
    {
        'country': 'Australia',
        'slug': 'melbourne',
        'name': 'The University of Melbourne',
        'campus_location': 'Parkville, Melbourne, Victoria',
        'courses': [
            ('Master of Information Technology', 'masters'),
            ('Bachelor of Science', 'bachelors'),
        ],
    },
    {
        'country': 'Australia',
        'slug': 'monash',
        'name': 'Monash University',
        'campus_location': 'Clayton, Melbourne, Victoria',
        'courses': [
            ('Master of Data Science', 'masters'),
            ('Bachelor of Computer Science', 'bachelors'),
        ],
    },
    {
        'country': 'United Kingdom',
        'slug': 'manchester',
        'name': 'The University of Manchester',
        'campus_location': 'Manchester, England',
        'courses': [
            ('MSc Advanced Computer Science', 'masters'),
            ('BSc Computer Science', 'bachelors'),
        ],
    },
    {
        'country': 'United Kingdom',
        'slug': 'bristol',
        'name': 'University of Bristol',
        'campus_location': 'Bristol, England',
        'courses': [
            ('MSc Data Science', 'masters'),
            ('BSc Computer Science', 'bachelors'),
        ],
    },
    {
        'country': 'Canada',
        'slug': 'toronto',
        'name': 'University of Toronto',
        'campus_location': 'Toronto, Ontario',
        'courses': [
            ('MSc Computer Science', 'masters'),
            ('Bachelor of Science', 'bachelors'),
        ],
    },
    {
        'country': 'Canada',
        'slug': 'ubc',
        'name': 'University of British Columbia',
        'campus_location': 'Vancouver, British Columbia',
        'courses': [
            ('Master of Data Science', 'masters'),
            ('BSc Computer Science', 'bachelors'),
        ],
    },
    {
        'country': 'New Zealand',
        'slug': 'auckland',
        'name': 'University of Auckland',
        'campus_location': 'Auckland',
        'courses': [
            ('Master of Information Technology', 'masters'),
            ('Bachelor of Science', 'bachelors'),
        ],
    },
    {
        'country': 'New Zealand',
        'slug': 'otago',
        'name': 'University of Otago',
        'campus_location': 'Dunedin',
        'courses': [
            ('Master of Applied Science', 'masters'),
            ('Bachelor of Science', 'bachelors'),
        ],
    },
    {
        'country': 'Malaysia',
        'slug': 'malaya',
        'name': 'Universiti Malaya',
        'campus_location': 'Kuala Lumpur',
        'courses': [
            ('Master of Computer Science', 'masters'),
            ('Bachelor of Computer Science', 'bachelors'),
        ],
    },
    {
        'country': 'Malaysia',
        'slug': 'apu',
        'name': 'Asia Pacific University of Technology & Innovation',
        'campus_location': 'Kuala Lumpur',
        'courses': [
            ('MSc in Software Engineering', 'masters'),
            ('BSc in Information Technology', 'bachelors'),
        ],
    },
    {
        'country': 'South Korea',
        'slug': 'kaist',
        'name': 'KAIST',
        'campus_location': 'Daejeon',
        'courses': [
            ('MS in Computer Science', 'masters'),
            ('BS in Computer Science', 'bachelors'),
        ],
    },
    {
        'country': 'South Korea',
        'slug': 'kyungsung',
        'name': 'Kyungsung University',
        'campus_location': 'Busan',
        'courses': [
            ('Graduate IT-related Program', 'masters'),
            ('Undergraduate IT-related Program', 'bachelors'),
        ],
    },
]


def seed_demo_catalog(apps, schema_editor):
    Country = apps.get_model('core', 'Country')
    University = apps.get_model('core', 'University')
    Course = apps.get_model('core', 'Course')

    country_map = {}
    for entry in DEMO_COUNTRIES:
        country, _ = Country.objects.get_or_create(
            name=entry['name'],
            defaults={
                'slug': entry['slug'],
                'display_name': entry['display_name'],
                'flag_emoji': entry['flag_emoji'],
                'display_order': entry['display_order'],
                'is_active': True,
            },
        )
        country_map[entry['name']] = country

    for uni_data in DEMO_UNIVERSITIES:
        uni, _ = University.objects.get_or_create(
            slug=uni_data['slug'],
            defaults={
                'country': country_map[uni_data['country']],
                'name': uni_data['name'],
                'campus_location': uni_data['campus_location'],
                'is_demo': True,
                'is_active': True,
            },
        )
        for course_name, degree_level in uni_data['courses']:
            Course.objects.get_or_create(
                university=uni,
                name=course_name,
                degree_level=degree_level,
                defaults={
                    'is_demo': True,
                    'is_active': True,
                },
            )


def unseed_demo_catalog(apps, schema_editor):
    Country = apps.get_model('core', 'Country')
    University = apps.get_model('core', 'University')
    Course = apps.get_model('core', 'Course')

    demo_slugs = [u['slug'] for u in DEMO_UNIVERSITIES]
    Course.objects.filter(university__slug__in=demo_slugs, is_demo=True).delete()
    University.objects.filter(slug__in=demo_slugs, is_demo=True).delete()
    Country.objects.filter(name__in=[c['name'] for c in DEMO_COUNTRIES]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0002_country_university_course_and_more'),
    ]

    operations = [
        migrations.RunPython(seed_demo_catalog, unseed_demo_catalog),
    ]
