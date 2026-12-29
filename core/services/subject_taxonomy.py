"""Subject/Major taxonomy seed, normalization, and discipline-relation helpers for StudyPath BD."""

from __future__ import annotations

import re
from functools import lru_cache

from django.utils.text import slugify


INITIAL_SUBJECT_TAXONOMY = [
    # Computing & Technology
    {
        'canonical_name': 'Computer Science',
        'discipline': 'Computing & Technology',
        'parent_discipline': 'Computing',
        'abbreviations': ['CS', 'BSc CS', 'B.Sc in CS'],
        'synonyms': ['Computing Science', 'Computer Studies', 'Comp Sci'],
        'related_disciplines': [
            'Computer Science and Engineering',
            'Software Engineering',
            'Information Technology',
            'Information Systems',
            'Artificial Intelligence',
            'Data Science',
            'Cybersecurity',
            'Computer Engineering',
            'Mathematics',
            'Statistics',
        ],
    },
    {
        'canonical_name': 'Computer Science and Engineering',
        'discipline': 'Computing & Technology',
        'parent_discipline': 'Computing',
        'abbreviations': ['CSE', 'CS&E', 'BSc CSE', 'B.Sc in CSE'],
        'synonyms': ['Computer Science & Engineering', 'Computer Science and Engineering (CSE)', 'Computer Science and Engineering (CSE/CS)'],
        'related_disciplines': [
            'Computer Science',
            'Software Engineering',
            'Information Technology',
            'Information Systems',
            'Artificial Intelligence',
            'Data Science',
            'Cybersecurity',
            'Computer Engineering',
            'Electrical and Computer Engineering',
            'Electronics and Communication Engineering',
        ],
    },
    {
        'canonical_name': 'Computer Science and Information Technology',
        'discipline': 'Computing & Technology',
        'parent_discipline': 'Computing',
        'abbreviations': ['CSIT'],
        'synonyms': ['CS & IT', 'Computer Science & Information Technology'],
        'related_disciplines': [
            'Computer Science',
            'Computer Science and Engineering',
            'Information Technology',
            'Software Engineering',
            'Information Systems',
            'Data Science',
        ],
    },
    {
        'canonical_name': 'Software Engineering',
        'discipline': 'Computing & Technology',
        'parent_discipline': 'Computing',
        'abbreviations': ['SWE', 'SE'],
        'synonyms': ['Software Systems Engineering', 'BSc Software Engineering'],
        'related_disciplines': [
            'Computer Science',
            'Computer Science and Engineering',
            'Information Technology',
            'Information Systems',
            'Cybersecurity',
            'Artificial Intelligence',
            'Data Science',
        ],
    },
    {
        'canonical_name': 'Information Technology',
        'discipline': 'Computing & Technology',
        'parent_discipline': 'Computing',
        'abbreviations': ['IT', 'BIT'],
        'synonyms': ['Information Tech', 'Applied Information Technology'],
        'related_disciplines': [
            'Computer Science',
            'Computer Science and Engineering',
            'Software Engineering',
            'Information Systems',
            'Cybersecurity',
            'Data Science',
            'Business Analytics',
        ],
    },
    {
        'canonical_name': 'Information Systems',
        'discipline': 'Computing & Technology',
        'parent_discipline': 'Computing',
        'abbreviations': ['IS', 'MIS', 'CIS'],
        'synonyms': ['Management Information Systems', 'Computer Information Systems', 'Business Information Systems'],
        'related_disciplines': [
            'Information Technology',
            'Computer Science',
            'Software Engineering',
            'Business Analytics',
            'Data Science',
            'Business Administration',
        ],
    },
    {
        'canonical_name': 'Artificial Intelligence',
        'discipline': 'Computing & Technology',
        'parent_discipline': 'Computing',
        'abbreviations': ['AI', 'ML'],
        'synonyms': ['Machine Learning', 'Artificial Intelligence and Machine Learning', 'Autonomous Systems'],
        'related_disciplines': [
            'Computer Science',
            'Computer Science and Engineering',
            'Data Science',
            'Software Engineering',
            'Mathematics',
            'Statistics',
        ],
    },
    {
        'canonical_name': 'Data Science',
        'discipline': 'Computing & Technology',
        'parent_discipline': 'Computing',
        'abbreviations': ['DS'],
        'synonyms': ['Data Analytics', 'Data Science and Analytics', 'Big Data'],
        'related_disciplines': [
            'Computer Science',
            'Computer Science and Engineering',
            'Artificial Intelligence',
            'Statistics',
            'Mathematics',
            'Information Technology',
            'Business Analytics',
        ],
    },
    {
        'canonical_name': 'Cybersecurity',
        'discipline': 'Computing & Technology',
        'parent_discipline': 'Computing',
        'abbreviations': ['CyberSec'],
        'synonyms': ['Cyber Security', 'Information Security', 'Network Security'],
        'related_disciplines': [
            'Computer Science',
            'Computer Science and Engineering',
            'Information Technology',
            'Software Engineering',
            'Computer Engineering',
        ],
    },
    {
        'canonical_name': 'Computer Engineering',
        'discipline': 'Computing & Technology',
        'parent_discipline': 'Computing',
        'abbreviations': ['CoE', 'CEng'],
        'synonyms': ['Computer Hardware Engineering', 'Computer Systems Engineering'],
        'related_disciplines': [
            'Computer Science and Engineering',
            'Electrical and Computer Engineering',
            'Electronics and Communication Engineering',
            'Electrical and Electronic Engineering',
            'Computer Science',
        ],
    },
    {
        'canonical_name': 'Electronics and Communication Engineering',
        'discipline': 'Computing & Technology',
        'parent_discipline': 'Engineering',
        'abbreviations': ['ECE', 'ETE'],
        'synonyms': ['Electronic and Telecommunication Engineering', 'Electronics & Communication'],
        'related_disciplines': [
            'Electrical and Electronic Engineering',
            'Electrical and Computer Engineering',
            'Computer Engineering',
            'Computer Science and Engineering',
        ],
    },
    {
        'canonical_name': 'Electrical and Computer Engineering',
        'discipline': 'Computing & Technology',
        'parent_discipline': 'Engineering',
        'abbreviations': ['ECE-Comp'],
        'synonyms': ['Electrical & Computer Engineering'],
        'related_disciplines': [
            'Electrical and Electronic Engineering',
            'Computer Engineering',
            'Computer Science and Engineering',
            'Electronics and Communication Engineering',
        ],
    },
    # Business & Management
    {
        'canonical_name': 'Business Administration',
        'discipline': 'Business & Management',
        'parent_discipline': 'Business',
        'abbreviations': ['BBA', 'BSBA'],
        'synonyms': [
            'Business Administration (BBA)',
            'Business Administration (MBA-related undergraduate background)',
            'Bachelor of Business Administration',
            'Business Studies',
            'Commerce',
        ],
        'related_disciplines': [
            'Management',
            'Marketing',
            'Finance',
            'Accounting',
            'International Business',
            'Human Resource Management',
            'Business Analytics',
            'Supply Chain Management',
            'Economics',
        ],
    },
    {
        'canonical_name': 'Accounting',
        'discipline': 'Business & Management',
        'parent_discipline': 'Business',
        'abbreviations': ['ACC'],
        'synonyms': ['Accounting and Finance', 'Accountancy', 'AIS', 'Accounting Information Systems'],
        'related_disciplines': ['Finance', 'Business Administration', 'Economics', 'Business Analytics', 'Management'],
    },
    {
        'canonical_name': 'Finance',
        'discipline': 'Business & Management',
        'parent_discipline': 'Business',
        'abbreviations': ['FIN'],
        'synonyms': ['Banking and Finance', 'Corporate Finance', 'Financial Management'],
        'related_disciplines': ['Accounting', 'Economics', 'Business Administration', 'Business Analytics', 'Mathematics'],
    },
    {
        'canonical_name': 'Marketing',
        'discipline': 'Business & Management',
        'parent_discipline': 'Business',
        'abbreviations': ['MKT'],
        'synonyms': ['Digital Marketing', 'Marketing Management', 'Brand Management'],
        'related_disciplines': ['Business Administration', 'Management', 'International Business', 'Media and Communication'],
    },
    {
        'canonical_name': 'Management',
        'discipline': 'Business & Management',
        'parent_discipline': 'Business',
        'abbreviations': ['MGT'],
        'synonyms': ['Business Management', 'Strategic Management', 'Operations Management'],
        'related_disciplines': [
            'Business Administration',
            'International Business',
            'Human Resource Management',
            'Supply Chain Management',
            'Marketing',
        ],
    },
    {
        'canonical_name': 'International Business',
        'discipline': 'Business & Management',
        'parent_discipline': 'Business',
        'abbreviations': ['IB'],
        'synonyms': ['International Trade', 'Global Business Management'],
        'related_disciplines': ['Business Administration', 'Management', 'Marketing', 'Economics', 'Supply Chain Management'],
    },
    {
        'canonical_name': 'Human Resource Management',
        'discipline': 'Business & Management',
        'parent_discipline': 'Business',
        'abbreviations': ['HRM', 'HR'],
        'synonyms': ['People Management', 'Organizational Management'],
        'related_disciplines': ['Business Administration', 'Management', 'Psychology'],
    },
    {
        'canonical_name': 'Economics',
        'discipline': 'Business & Management',
        'parent_discipline': 'Economics & Business',
        'abbreviations': ['ECON'],
        'synonyms': ['Applied Economics', 'Development Economics', 'Econometrics'],
        'related_disciplines': ['Finance', 'Business Analytics', 'Business Administration', 'Statistics', 'Mathematics', 'Public Administration'],
    },
    {
        'canonical_name': 'Business Analytics',
        'discipline': 'Business & Management',
        'parent_discipline': 'Business & Quantitative',
        'abbreviations': ['BA'],
        'synonyms': ['Management Analytics', 'Business Intelligence'],
        'related_disciplines': ['Data Science', 'Statistics', 'Finance', 'Information Systems', 'Business Administration', 'Economics'],
    },
    {
        'canonical_name': 'Supply Chain Management',
        'discipline': 'Business & Management',
        'parent_discipline': 'Business',
        'abbreviations': ['SCM'],
        'synonyms': ['Logistics and Supply Chain Management', 'Operations and Supply Chain'],
        'related_disciplines': ['Management', 'Business Administration', 'Industrial and Production Engineering', 'International Business'],
    },
    # Engineering
    {
        'canonical_name': 'Civil Engineering',
        'discipline': 'Engineering',
        'parent_discipline': 'Engineering',
        'abbreviations': ['CE'],
        'synonyms': ['Structural Engineering', 'Civil and Environmental Engineering'],
        'related_disciplines': ['Architecture', 'Environmental Science', 'Mechanical Engineering'],
    },
    {
        'canonical_name': 'Electrical and Electronic Engineering',
        'discipline': 'Engineering',
        'parent_discipline': 'Engineering',
        'abbreviations': ['EEE'],
        'synonyms': ['Electrical Engineering', 'Electronic Engineering', 'Electrical & Electronic Engineering'],
        'related_disciplines': [
            'Electronics and Communication Engineering',
            'Electrical and Computer Engineering',
            'Computer Engineering',
            'Mechatronics',
            'Computer Science and Engineering',
        ],
    },
    {
        'canonical_name': 'Mechanical Engineering',
        'discipline': 'Engineering',
        'parent_discipline': 'Engineering',
        'abbreviations': ['ME'],
        'synonyms': ['Mechanical & Manufacturing Engineering', 'Aerospace and Mechanical Engineering'],
        'related_disciplines': ['Mechatronics', 'Industrial and Production Engineering', 'Chemical Engineering', 'Civil Engineering'],
    },
    {
        'canonical_name': 'Industrial and Production Engineering',
        'discipline': 'Engineering',
        'parent_discipline': 'Engineering',
        'abbreviations': ['IPE'],
        'synonyms': ['Industrial Engineering', 'Manufacturing Engineering'],
        'related_disciplines': ['Mechanical Engineering', 'Supply Chain Management', 'Management'],
    },
    {
        'canonical_name': 'Textile Engineering',
        'discipline': 'Engineering',
        'parent_discipline': 'Engineering',
        'abbreviations': ['TE'],
        'synonyms': ['Textile Technology', 'Apparel Engineering'],
        'related_disciplines': ['Chemical Engineering', 'Industrial and Production Engineering', 'Fashion Design'],
    },
    {
        'canonical_name': 'Chemical Engineering',
        'discipline': 'Engineering',
        'parent_discipline': 'Engineering',
        'abbreviations': ['ChE'],
        'synonyms': ['Process Engineering', 'Biochemical Engineering'],
        'related_disciplines': ['Chemistry', 'Biotechnology', 'Environmental Science', 'Mechanical Engineering'],
    },
    {
        'canonical_name': 'Architecture',
        'discipline': 'Engineering',
        'parent_discipline': 'Design & Built Environment',
        'abbreviations': ['B.Arch', 'Arch'],
        'synonyms': ['Architectural Studies', 'Urban Design'],
        'related_disciplines': ['Civil Engineering', 'Graphic Design', 'Fine Arts'],
    },
    {
        'canonical_name': 'Mechatronics',
        'discipline': 'Engineering',
        'parent_discipline': 'Engineering',
        'abbreviations': [],
        'synonyms': ['Mechatronics Engineering', 'Robotics and Mechatronics'],
        'related_disciplines': ['Mechanical Engineering', 'Electrical and Electronic Engineering', 'Computer Engineering'],
    },
    {
        'canonical_name': 'Biomedical Engineering',
        'discipline': 'Engineering',
        'parent_discipline': 'Engineering & Life Sciences',
        'abbreviations': ['BME'],
        'synonyms': ['Bioengineering', 'Medical Engineering'],
        'related_disciplines': ['Biotechnology', 'Electrical and Electronic Engineering', 'Mechanical Engineering', 'Biochemistry'],
    },
    # Science & Mathematics
    {
        'canonical_name': 'Mathematics',
        'discipline': 'Science & Mathematics',
        'parent_discipline': 'Science',
        'abbreviations': ['MATH'],
        'synonyms': ['Applied Mathematics', 'Pure Mathematics'],
        'related_disciplines': ['Statistics', 'Data Science', 'Computer Science', 'Physics', 'Economics', 'Finance'],
    },
    {
        'canonical_name': 'Statistics',
        'discipline': 'Science & Mathematics',
        'parent_discipline': 'Science',
        'abbreviations': ['STAT'],
        'synonyms': ['Applied Statistics', 'Biostatistics'],
        'related_disciplines': ['Mathematics', 'Data Science', 'Business Analytics', 'Economics', 'Computer Science'],
    },
    {
        'canonical_name': 'Physics',
        'discipline': 'Science & Mathematics',
        'parent_discipline': 'Science',
        'abbreviations': ['PHY'],
        'synonyms': ['Applied Physics', 'Theoretical Physics'],
        'related_disciplines': ['Mathematics', 'Electrical and Electronic Engineering', 'Mechanical Engineering', 'Chemistry'],
    },
    {
        'canonical_name': 'Chemistry',
        'discipline': 'Science & Mathematics',
        'parent_discipline': 'Science',
        'abbreviations': ['CHEM'],
        'synonyms': ['Applied Chemistry', 'Analytical Chemistry'],
        'related_disciplines': ['Chemical Engineering', 'Biochemistry', 'Pharmacy', 'Environmental Science'],
    },
    {
        'canonical_name': 'Biotechnology',
        'discipline': 'Science & Mathematics',
        'parent_discipline': 'Life Sciences',
        'abbreviations': ['BGE', 'Biotech'],
        'synonyms': ['Biotechnology and Genetic Engineering', 'Genetic Engineering'],
        'related_disciplines': ['Biochemistry', 'Microbiology', 'Biomedical Engineering', 'Pharmacy', 'Agriculture'],
    },
    {
        'canonical_name': 'Microbiology',
        'discipline': 'Science & Mathematics',
        'parent_discipline': 'Life Sciences',
        'abbreviations': ['MIB'],
        'synonyms': ['Applied Microbiology', 'Medical Microbiology'],
        'related_disciplines': ['Biotechnology', 'Biochemistry', 'Public Health', 'Pharmacy'],
    },
    {
        'canonical_name': 'Biochemistry',
        'discipline': 'Science & Mathematics',
        'parent_discipline': 'Life Sciences',
        'abbreviations': ['BMB'],
        'synonyms': ['Biochemistry and Molecular Biology', 'Molecular Biology'],
        'related_disciplines': ['Biotechnology', 'Microbiology', 'Chemistry', 'Pharmacy', 'Nutrition'],
    },
    {
        'canonical_name': 'Environmental Science',
        'discipline': 'Science & Mathematics',
        'parent_discipline': 'Science',
        'abbreviations': ['ENV', 'ES'],
        'synonyms': ['Environmental Studies', 'Environmental Management'],
        'related_disciplines': ['Civil Engineering', 'Chemical Engineering', 'Agriculture', 'Chemistry', 'Public Health'],
    },
    {
        'canonical_name': 'Agriculture',
        'discipline': 'Science & Mathematics',
        'parent_discipline': 'Life Sciences',
        'abbreviations': ['AGRI'],
        'synonyms': ['Agricultural Science', 'Agronomy'],
        'related_disciplines': ['Biotechnology', 'Environmental Science', 'Microbiology', 'Nutrition'],
    },
    {
        'canonical_name': 'Pharmacy',
        'discipline': 'Science & Mathematics',
        'parent_discipline': 'Health & Life Sciences',
        'abbreviations': ['B.Pharm', 'Pharm'],
        'synonyms': ['Pharmaceutical Sciences', 'Pharmacology'],
        'related_disciplines': ['Chemistry', 'Biochemistry', 'Biotechnology', 'Microbiology', 'Public Health'],
    },
    # Arts, Humanities & Social Science
    {
        'canonical_name': 'English',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Humanities',
        'abbreviations': ['ENG'],
        'synonyms': ['English Language', 'ELT', 'TESOL', 'Applied Linguistics'],
        'related_disciplines': ['English Literature', 'Education', 'Media and Communication', 'Journalism'],
    },
    {
        'canonical_name': 'English Literature',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Humanities',
        'abbreviations': [],
        'synonyms': ['Literature in English', 'Comparative Literature'],
        'related_disciplines': ['English', 'History', 'Journalism', 'Media and Communication', 'Education'],
    },
    {
        'canonical_name': 'Law',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Law & Policy',
        'abbreviations': ['LLB', 'LL.B'],
        'synonyms': ['Legal Studies', 'Jurisprudence', 'Bachelor of Laws'],
        'related_disciplines': ['Political Science', 'International Relations', 'Public Administration'],
    },
    {
        'canonical_name': 'Sociology',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Social Sciences',
        'abbreviations': ['SOC'],
        'synonyms': ['Social Research', 'Social Work'],
        'related_disciplines': ['Anthropology', 'Development Studies', 'Psychology', 'Political Science', 'Public Health'],
    },
    {
        'canonical_name': 'Psychology',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Social Sciences',
        'abbreviations': ['PSY'],
        'synonyms': ['Applied Psychology', 'Clinical Psychology', 'Cognitive Science'],
        'related_disciplines': ['Sociology', 'Education', 'Human Resource Management', 'Public Health'],
    },
    {
        'canonical_name': 'Political Science',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Social Sciences',
        'abbreviations': ['POL'],
        'synonyms': ['Politics', 'Government and Politics'],
        'related_disciplines': ['International Relations', 'Public Administration', 'Law', 'Sociology', 'Development Studies'],
    },
    {
        'canonical_name': 'Public Administration',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Social Sciences',
        'abbreviations': ['PA', 'MPA'],
        'synonyms': ['Public Policy', 'Governance and Public Policy'],
        'related_disciplines': ['Political Science', 'International Relations', 'Development Studies', 'Economics'],
    },
    {
        'canonical_name': 'International Relations',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Social Sciences',
        'abbreviations': ['IR'],
        'synonyms': ['Global Affairs', 'Diplomacy and International Studies'],
        'related_disciplines': ['Political Science', 'Public Administration', 'Law', 'Development Studies'],
    },
    {
        'canonical_name': 'Media and Communication',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Media & Communication',
        'abbreviations': ['MSJ', 'MCJ'],
        'synonyms': ['Mass Communication', 'Media Studies', 'Communication Studies'],
        'related_disciplines': ['Journalism', 'Marketing', 'English', 'Graphic Design'],
    },
    {
        'canonical_name': 'Journalism',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Media & Communication',
        'abbreviations': [],
        'synonyms': ['Broadcast Journalism', 'Digital Journalism'],
        'related_disciplines': ['Media and Communication', 'English', 'English Literature', 'Political Science'],
    },
    {
        'canonical_name': 'Graphic Design',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Design & Arts',
        'abbreviations': [],
        'synonyms': ['Visual Communication', 'Communication Design'],
        'related_disciplines': ['Fine Arts', 'Media and Communication', 'Fashion Design', 'Architecture'],
    },
    {
        'canonical_name': 'Fine Arts',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Design & Arts',
        'abbreviations': ['BFA'],
        'synonyms': ['Visual Arts', 'Studio Art'],
        'related_disciplines': ['Graphic Design', 'Fashion Design', 'Architecture', 'History'],
    },
    {
        'canonical_name': 'Education',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Education',
        'abbreviations': ['B.Ed', 'IER'],
        'synonyms': ['Educational Studies', 'Teaching and Learning', 'Pedagogy'],
        'related_disciplines': ['English', 'Psychology', 'Sociology'],
    },
    {
        'canonical_name': 'History',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Humanities',
        'abbreviations': [],
        'synonyms': ['Modern History', 'World History'],
        'related_disciplines': ['Political Science', 'English Literature', 'Anthropology', 'International Relations'],
    },
    {
        'canonical_name': 'Anthropology',
        'discipline': 'Arts, Humanities & Social Science',
        'parent_discipline': 'Social Sciences',
        'abbreviations': [],
        'synonyms': ['Social Anthropology', 'Cultural Anthropology'],
        'related_disciplines': ['Sociology', 'Development Studies', 'History'],
    },
    # Health & Others
    {
        'canonical_name': 'Public Health',
        'discipline': 'Health & Others',
        'parent_discipline': 'Health',
        'abbreviations': ['MPH', 'PH'],
        'synonyms': ['Global Health', 'Epidemiology', 'Community Health'],
        'related_disciplines': ['Nursing', 'Microbiology', 'Nutrition', 'Sociology', 'Pharmacy', 'Development Studies'],
    },
    {
        'canonical_name': 'Nursing',
        'discipline': 'Health & Others',
        'parent_discipline': 'Health',
        'abbreviations': ['BSN'],
        'synonyms': ['Nursing Science', 'Clinical Nursing'],
        'related_disciplines': ['Public Health', 'Physiotherapy', 'Nutrition'],
    },
    {
        'canonical_name': 'Physiotherapy',
        'discipline': 'Health & Others',
        'parent_discipline': 'Health',
        'abbreviations': ['BPT'],
        'synonyms': ['Physical Therapy', 'Rehabilitation Science'],
        'related_disciplines': ['Nursing', 'Public Health', 'Nutrition'],
    },
    {
        'canonical_name': 'Nutrition',
        'discipline': 'Health & Others',
        'parent_discipline': 'Health',
        'abbreviations': ['INFS'],
        'synonyms': ['Nutrition and Food Science', 'Food and Nutrition', 'Dietetics'],
        'related_disciplines': ['Public Health', 'Biochemistry', 'Agriculture', 'Nursing'],
    },
    {
        'canonical_name': 'Hospitality and Tourism Management',
        'discipline': 'Health & Others',
        'parent_discipline': 'Business & Services',
        'abbreviations': ['HTM', 'THM'],
        'synonyms': ['Tourism and Hospitality Management', 'Hotel Management'],
        'related_disciplines': ['Business Administration', 'Management', 'Marketing'],
    },
    {
        'canonical_name': 'Fashion Design',
        'discipline': 'Health & Others',
        'parent_discipline': 'Design & Arts',
        'abbreviations': ['FD'],
        'synonyms': ['Fashion and Textile Design', 'Apparel Design'],
        'related_disciplines': ['Textile Engineering', 'Graphic Design', 'Fine Arts'],
    },
    {
        'canonical_name': 'Development Studies',
        'discipline': 'Health & Others',
        'parent_discipline': 'Social Sciences',
        'abbreviations': ['DS-Social', 'DevStudies'],
        'synonyms': ['International Development', 'Sustainable Development'],
        'related_disciplines': ['Economics', 'Sociology', 'Political Science', 'Public Administration', 'Public Health'],
    },
]


def _clean_text(value: str) -> str:
    return re.sub(r'\s+', ' ', (value or '').strip())


def _canonical_key(value: str) -> str:
    cleaned = _clean_text(value).lower()
    cleaned = re.sub(r'^(b\.?\s*sc\.?|b\.?\s*a\.?|b\.?\s*eng\.?|b\.?\s*com\.?|bachelor(?:\'s)?(?:\s+of)?(?:\s+science|\s+arts|\s+engineering|\s+business)?)\s+(?:in\s+)?', '', cleaned)
    cleaned = re.sub(r'[\(\)\.,/&_-]+', ' ', cleaned)
    return re.sub(r'\s+', ' ', cleaned).strip()


def ensure_subject_taxonomy() -> int:
    """Idempotently populate the SubjectTaxonomy table without deleting admin edits."""
    from core.models import SubjectTaxonomy

    created_or_updated = 0
    for idx, item in enumerate(INITIAL_SUBJECT_TAXONOMY, start=1):
        canonical = item['canonical_name']
        slug = slugify(canonical)[:175]
        obj, created = SubjectTaxonomy.objects.get_or_create(
            slug=slug,
            defaults={
                'canonical_name': canonical,
                'discipline': item['discipline'],
                'parent_discipline': item.get('parent_discipline', ''),
                'abbreviations': item.get('abbreviations', []),
                'synonyms': item.get('synonyms', []),
                'related_disciplines': item.get('related_disciplines', []),
                'evidence_source': 'Initial StudyPath BD normalized taxonomy',
                'display_order': idx,
                'is_active': True,
            },
        )
        if not created:
            changed = False
            if obj.canonical_name != canonical:
                obj.canonical_name = canonical
                changed = True
            if not obj.abbreviations and item.get('abbreviations'):
                obj.abbreviations = item['abbreviations']
                changed = True
            if not obj.synonyms and item.get('synonyms'):
                obj.synonyms = item['synonyms']
                changed = True
            if not obj.related_disciplines and item.get('related_disciplines'):
                obj.related_disciplines = item['related_disciplines']
                changed = True
            if changed:
                obj.save(update_fields=['canonical_name', 'abbreviations', 'synonyms', 'related_disciplines', 'updated_at'])
        created_or_updated += 1
    clear_taxonomy_cache()
    return created_or_updated


@lru_cache(maxsize=1)
def _load_taxonomy_records():
    from core.models import SubjectTaxonomy

    if not SubjectTaxonomy.objects.exists():
        ensure_subject_taxonomy()
    rows = list(SubjectTaxonomy.objects.filter(is_active=True).order_by('display_order', 'canonical_name'))
    by_exact = {}
    by_abbrev = {}
    by_synonym = {}
    for row in rows:
        canon_key = _canonical_key(row.canonical_name)
        if canon_key:
            by_exact[canon_key] = row
        by_exact[row.canonical_name.lower()] = row
        for abbr in row.abbreviations or []:
            k = _canonical_key(abbr)
            if k:
                by_abbrev[k] = row
                by_abbrev[abbr.lower().strip()] = row
        for syn in row.synonyms or []:
            k = _canonical_key(syn)
            if k:
                by_synonym[k] = row
                by_synonym[syn.lower().strip()] = row
    return rows, by_exact, by_abbrev, by_synonym


def clear_taxonomy_cache():
    _load_taxonomy_records.cache_clear()
    _compiled_key_scan_matcher.cache_clear()
    _normalize_subject_cached.cache_clear()
    try:
        from core.services.subject_matcher import clear_subject_matcher_cache
        clear_subject_matcher_cache()
    except Exception:
        pass


@lru_cache(maxsize=1)
def _compiled_key_scan_matcher():
    rows, _, _, _ = _load_taxonomy_records()
    by_scan = {}
    for row in rows:
        for cand in [row.canonical_name] + list(row.synonyms or []):
            cand_key = _canonical_key(cand)
            if len(cand_key) >= 4:
                by_scan.setdefault(cand_key, row)
    ordered = sorted(by_scan.keys(), key=len, reverse=True)
    if not ordered:
        return None, {}
    pattern = re.compile(r'(?:^|\s)(' + '|'.join(re.escape(k) for k in ordered) + r')(?=$|\s)')
    return pattern, by_scan


@lru_cache(maxsize=4096)
def _normalize_subject_cached(raw: str) -> tuple:
    """Cached tuple computation for subject normalization."""
    if not raw:
        return ('', '', None, '', '', '', '', ())

    rows, by_exact, by_abbrev, by_synonym = _load_taxonomy_records()
    lowered = raw.lower()
    key = _canonical_key(raw)

    match_obj = None
    confidence = 'custom'

    if lowered in by_exact or key in by_exact:
        match_obj = by_exact.get(lowered) or by_exact.get(key)
        confidence = 'exact'
    elif lowered in by_abbrev or key in by_abbrev:
        match_obj = by_abbrev.get(lowered) or by_abbrev.get(key)
        confidence = 'abbreviation'
    elif lowered in by_synonym or key in by_synonym:
        match_obj = by_synonym.get(lowered) or by_synonym.get(key)
        confidence = 'synonym'
    else:
        # Careful word-boundary match (longest canonical/synonym substring inside multi-word title like "BSc Honors in Software Engineering")
        scan_re, by_scan = _compiled_key_scan_matcher()
        best_score = 0
        best_row = None
        if scan_re is not None:
            pos = 0
            while pos < len(key):
                m = scan_re.search(key, pos)
                if not m:
                    break
                matched_key = m.group(1)
                if len(matched_key) > best_score:
                    best_score = len(matched_key)
                    best_row = by_scan.get(matched_key)
                pos = m.start(1) + 1
        if best_row is not None:
            match_obj = best_row
            confidence = 'synonym'

    if match_obj is not None:
        return (
            raw,
            match_obj.canonical_name,
            match_obj.pk,
            match_obj.canonical_name,
            match_obj.discipline,
            match_obj.parent_discipline,
            confidence,
            tuple(match_obj.related_disciplines or []),
        )

    return (raw, raw, None, '', '', '', 'custom', ())


def normalize_subject(raw_text: str) -> dict:
    """
    Normalize student or course subject string against SubjectTaxonomy.

    Returns dict with keys:
      raw, normalized, taxonomy_id, canonical_name, discipline,
      parent_discipline, confidence, related_disciplines
    """
    raw = _clean_text(raw_text)
    if not raw:
        return {
            'raw': '',
            'normalized': '',
            'taxonomy_id': None,
            'canonical_name': '',
            'discipline': '',
            'parent_discipline': '',
            'confidence': '',
            'related_disciplines': [],
        }

    r_raw, norm_val, tax_id, canon, disc, pdisc, conf, rel = _normalize_subject_cached(raw)
    return {
        'raw': r_raw,
        'normalized': norm_val,
        'taxonomy_id': tax_id,
        'canonical_name': canon,
        'discipline': disc,
        'parent_discipline': pdisc,
        'confidence': conf,
        'related_disciplines': list(rel),
    }


def get_subject_suggestions(query: str = '', limit: int = 30) -> list[dict]:
    """Return autocomplete suggestions grouped or ranked for searchable Subject / Major input."""
    rows, _, _, _ = _load_taxonomy_records()
    q = _clean_text(query).lower()
    scored = []
    for idx, row in enumerate(rows):
        hay_canon = row.canonical_name.lower()
        hay_abbr = ' '.join(row.abbreviations or []).lower()
        hay_syn = ' '.join(row.synonyms or []).lower()
        if not q:
            scored.append((0, idx, row))
            continue
        if hay_canon.startswith(q) or any(a.lower().startswith(q) for a in (row.abbreviations or [])):
            scored.append((0, idx, row))
        elif q in hay_canon or q in hay_abbr or q in hay_syn or q in row.discipline.lower():
            scored.append((1, idx, row))
    scored.sort(key=lambda item: (item[0], item[1]))
    results = []
    for _, _, row in scored[:limit]:
        results.append({
            'id': row.pk,
            'canonical_name': row.canonical_name,
            'discipline': row.discipline,
            'abbreviations': list(row.abbreviations or []),
            'label': (
                f"{row.canonical_name} ({', '.join(row.abbreviations[:2])})"
                if row.abbreviations
                else row.canonical_name
            ),
        })
    return results
