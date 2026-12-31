"""Deterministic, evidence-backed subject/major matching engine for StudyPath BD."""

from __future__ import annotations

from functools import lru_cache
import re

from core.services.subject_taxonomy import normalize_subject

MATCH_STRONG = 'strong_match'
MATCH_RELATED = 'related_match'
MATCH_POTENTIAL_ADDITIONAL = 'potential_additional'
MATCH_SUBJECT_NOT_PROVIDED = 'subject_not_provided'
MATCH_NEEDS_VERIFICATION = 'needs_verification'
MATCH_NOT_ELIGIBLE = 'not_eligible'

MATCH_CATEGORY_LABELS = {
    MATCH_STRONG: 'Strong Academic Match',
    MATCH_RELATED: 'Related Subject Match',
    MATCH_POTENTIAL_ADDITIONAL: 'Potential Match — Additional Requirements',
    MATCH_SUBJECT_NOT_PROVIDED: 'Academic Match — Subject Not Provided',
    MATCH_NEEDS_VERIFICATION: 'Requirements Need Verification',
    MATCH_NOT_ELIGIBLE: 'Does Not Currently Meet Published Requirements',
}

# Discipline family compatibility map (non-transitive strict academic adjacency)
DISCIPLINE_RELATION_FAMILIES = {
    'Computing & Technology': {'Computing & Technology', 'Engineering', 'Science & Mathematics'},
    'Business & Management': {'Business & Management'},
    'Engineering': {'Engineering', 'Computing & Technology'},
    'Science & Mathematics': {'Science & Mathematics', 'Computing & Technology'},
    'Arts, Humanities & Social Science': {'Arts, Humanities & Social Science'},
    'Health & Others': {'Health & Others', 'Science & Mathematics'},
}

# Specialist / licensed / strict-prerequisite subject clusters that must NOT match unrelated backgrounds
STRICT_SUBJECT_CLUSTERS = {
    'computing': {
        'Computer Science', 'Computer Science and Engineering', 'Computer Science and Information Technology',
        'Software Engineering', 'Information Technology', 'Artificial Intelligence', 'Data Science',
        'Cybersecurity', 'Computer Engineering',
    },
    'civil_mech_chem_arch': {
        'Civil Engineering', 'Mechanical Engineering', 'Chemical Engineering',
        'Industrial and Production Engineering', 'Textile Engineering', 'Architecture', 'Biomedical Engineering',
    },
    'electrical': {
        'Electrical and Electronic Engineering', 'Electronics and Communication Engineering',
        'Electrical and Computer Engineering', 'Mechatronics',
    },
    'business_quant': {
        'Business Administration', 'Accounting', 'Finance', 'Marketing', 'Management',
        'International Business', 'Human Resource Management', 'Supply Chain Management',
        'Business Analytics', 'Economics',
    },
    'pure_science': {
        'Mathematics', 'Statistics', 'Physics', 'Chemistry', 'Biotechnology',
        'Microbiology', 'Biochemistry', 'Environmental Science', 'Agriculture',
    },
    'clinical_health': {
        'Pharmacy', 'Nursing', 'Physiotherapy', 'Nutrition',
    },
    'law': {'Law'},
    'humanities': {
        'English', 'English Literature', 'History', 'Sociology', 'Psychology',
        'Political Science', 'Public Administration', 'International Relations',
        'Media and Communication', 'Journalism', 'Education', 'Anthropology',
    },
    'design': {'Graphic Design', 'Fine Arts', 'Fashion Design'},
}

CLUSTER_COMPATIBILITY = {
    'computing': {'computing', 'electrical', 'pure_science'},
    'electrical': {'electrical', 'computing'},
    'civil_mech_chem_arch': {'civil_mech_chem_arch'},
    'business_quant': {'business_quant'},
    'pure_science': {'pure_science', 'computing', 'clinical_health'},
    'clinical_health': {'clinical_health', 'pure_science'},
    'law': {'law', 'humanities'},
    'humanities': {'humanities'},
    'design': {'design'},
}

TITLE_STOPWORDS = (
    'msc', 'ma', 'meng', 'mba', 'mres', 'mphil', 'llm', 'mph', 'master', 'masters',
    'in', 'of', 'and', 'with', 'for', 'the', 'by', 'research', 'taught', 'science',
    'arts', 'engineering', 'studies', 'applied', 'advanced', 'international', 'global',
    'msc in', 'ma in', 'master of', 'bachelor of', 'honours', 'hons',
)


def _cluster_for_subject(canonical_name: str) -> str:
    if not canonical_name:
        return ''
    for cluster, members in STRICT_SUBJECT_CLUSTERS.items():
        if canonical_name in members:
            return cluster
    return ''


@lru_cache(maxsize=1)
def _compiled_subject_scan_patterns():
    """Compile two mega-regexes once per process so course text scanning avoids 300x re.search loops."""
    from core.services.subject_taxonomy import _load_taxonomy_records

    rows, _, _, _ = _load_taxonomy_records()
    cand_to_canon = {}
    abbr_to_canon = {}
    for row in rows:
        for cand in [row.canonical_name] + [s for s in (row.synonyms or []) if len(s) >= 5]:
            cand_l = cand.lower().strip()
            if len(cand_l) >= 5:
                cand_to_canon.setdefault(cand_l, row.canonical_name)
        for abbr in (row.abbreviations or []):
            ab = abbr.strip()
            if len(ab) >= 3 and ab.isupper():
                abbr_to_canon.setdefault(ab, row.canonical_name)

    cand_keys = sorted(cand_to_canon.keys(), key=len, reverse=True)
    abbr_keys = sorted(abbr_to_canon.keys(), key=len, reverse=True)
    cand_re = re.compile(
        r'(?<![a-z])(?:' + '|'.join(re.escape(k) for k in cand_keys) + r')(?![a-z])'
    ) if cand_keys else None
    abbr_re = re.compile(
        r'\b(?:' + '|'.join(re.escape(k) for k in abbr_keys) + r')\b'
    ) if abbr_keys else None
    return cand_re, cand_to_canon, abbr_re, abbr_to_canon


@lru_cache(maxsize=16384)
def _extract_candidate_subjects_cached(text: str) -> tuple[str, ...]:
    """Split requirement prose/lists and extract all recognized canonical subjects (cached)."""
    if not text:
        return ()
    # Strip boilerplate English-proficiency clauses so "taught in English" / "English language" never becomes a degree subject
    sanitized_text = re.sub(
        r'\b(?:taught\s+in\s+english|english\s+(?:language|proficiency|test|ability|requirement|requirements|waiver|qualification|entry))\b',
        ' ',
        text,
        flags=re.IGNORECASE,
    )
    found = []
    seen = set()
    parts = re.split(r'[,;/|\n]|\bor\b|\band\b', sanitized_text, flags=re.IGNORECASE)
    for part in parts:
        cleaned = re.sub(r'\s+', ' ', part).strip(' .:-()[]')
        if len(cleaned) < 2 or len(cleaned) > 220:
            continue
        norm = normalize_subject(cleaned)
        canon = norm.get('canonical_name')
        if canon and canon not in seen:
            seen.add(canon)
            found.append(canon)

    cand_re, cand_to_canon, abbr_re, abbr_to_canon = _compiled_subject_scan_patterns()
    if cand_re is not None:
        lowered = sanitized_text.lower()
        for m in cand_re.finditer(lowered):
            canon = cand_to_canon.get(m.group(0))
            if canon and canon not in seen:
                seen.add(canon)
                found.append(canon)
    if abbr_re is not None:
        for m in abbr_re.finditer(sanitized_text):
            canon = abbr_to_canon.get(m.group(0))
            if canon and canon not in seen:
                seen.add(canon)
                found.append(canon)
    return tuple(found)


def _extract_candidate_subjects_from_text(text: str) -> list[str]:
    return list(_extract_candidate_subjects_cached(text or ''))


_RE_MOD_PREREQ = re.compile(r'\b(module|programming|calculus|linear algebra|statistics|coursework|credit|unit)\b', re.I)
_RE_ANY_DISC = re.compile(r'\b(any\s+discipline|any\s+subject|from\s+any\s+background|all\s+disciplines|any\s+undergraduate\s+degree)\b')
_RE_CONVERSION = re.compile(r'\b(conversion\s+course|conversion\s+programme|conversion\s+master|non-computing\s+graduates|no\s+prior\s+computing)\b')
_RE_CASE_BY_CASE = re.compile(r'\b(case[\s-]+by[\s-]+case|considered\s+individually)\b')
_RE_WORK_EXP = re.compile(r'\b(\d+\+?\s*years?.*\bexperience\b|\bwork\s+experience\b|\bprofessional\s+experience\b)\b')
_RE_PORTFOLIO = re.compile(r'\b(portfolio|design\s+folio|audition|showreel)\b')
_COURSE_SUBJECT_RULE_CACHE = {}


def clear_subject_matcher_cache():
    _compiled_subject_scan_patterns.cache_clear()
    _extract_candidate_subjects_cached.cache_clear()
    _COURSE_SUBJECT_RULE_CACHE.clear()


def extract_course_subject_rules(course, academic_requirements=None) -> dict:
    """
    Collect explicit verified AcademicRequirement rules plus safe title/subject signals.
    Never invents conversion/any-discipline permissions if unverified.
    """
    reqs = list(academic_requirements or [])
    req_sig = tuple(
        (
            r.pk,
            r.verification_status,
            r.any_discipline,
            r.conversion_course,
            r.case_by_case,
            r.required_degree_subject,
            r.accepted_subjects,
            r.required_subjects,
            tuple(r.accepted_disciplines or ()),
            tuple(r.related_disciplines or ()),
        )
        for r in reqs
    )
    cache_key = (
        getattr(course, 'pk', None),
        course.name or '',
        getattr(course, 'subject_area', '') or '',
        getattr(course, 'specialization', '') or '',
        course.academic_background_requirements or '',
        course.subject_prerequisites or '',
        course.additional_requirements or '',
        course.official_source_url or '',
        getattr(course, 'entry_requirements_source_url', '') or '',
        req_sig,
    )
    cached_rule = _COURSE_SUBJECT_RULE_CACHE.get(cache_key)
    if cached_rule is not None:
        return dict(cached_rule)

    accepted_subjects = []
    related_subjects = []
    required_modules = []
    work_experience = ''
    portfolio_req = ''
    min_duration = ''
    any_discipline = False
    conversion_course = False
    case_by_case = False
    verified_rule = False
    source_urls = []
    evidence_ids = []
    supporting_excerpts = []

    if course.official_source_url:
        source_urls.append(course.official_source_url)
    if getattr(course, 'entry_requirements_source_url', ''):
        source_urls.append(course.entry_requirements_source_url)

    for req in reqs:
        verified_rule = verified_rule or (req.verification_status in ('VERIFIED', 'PUBLISHED', 'ACTIVE', ''))
        evidence_ids.append(f'req:{req.pk}')
        if req.official_source_url:
            source_urls.append(req.official_source_url)
        if req.supporting_text:
            supporting_excerpts.append(req.supporting_text[:280])
        if req.any_discipline:
            any_discipline = True
        if req.conversion_course:
            conversion_course = True
        if req.case_by_case:
            case_by_case = True
        if req.work_experience_requirement and not work_experience:
            work_experience = req.work_experience_requirement
        if getattr(req, 'portfolio_requirement', '') and not portfolio_req:
            portfolio_req = req.portfolio_requirement
        if getattr(req, 'min_bachelor_duration', '') and not min_duration:
            min_duration = req.min_bachelor_duration
        if getattr(req, 'required_modules', ''):
            required_modules.append(req.required_modules)
        if req.prerequisite_requirements and (
            req.prerequisite_requirements.strip() != (course.academic_background_requirements or '').strip()
        ):
            # Only treat as extra module prerequisites if distinct from general degree description
            if _RE_MOD_PREREQ.search(req.prerequisite_requirements):
                required_modules.append(req.prerequisite_requirements)
        for item in (req.accepted_disciplines or []):
            norm = normalize_subject(str(item))
            val = norm.get('canonical_name') or str(item).strip()
            if val and val not in accepted_subjects:
                accepted_subjects.append(val)
        for item in (req.related_disciplines or []):
            norm = normalize_subject(str(item))
            val = norm.get('canonical_name') or str(item).strip()
            if val and val not in related_subjects:
                related_subjects.append(val)
        for txt in (req.required_degree_subject, req.accepted_subjects, req.required_subjects, req.supporting_text):
            for subj in _extract_candidate_subjects_from_text(txt):
                if subj not in accepted_subjects:
                    accepted_subjects.append(subj)

    course_text_blob = ' '.join(
        filter(
            None,
            [
                course.academic_background_requirements,
                course.subject_prerequisites,
                course.additional_requirements,
            ],
        )
    )
    if course_text_blob:
        for subj in _extract_candidate_subjects_from_text(course_text_blob):
            if subj not in accepted_subjects:
                accepted_subjects.append(subj)

    combined_rule_text = ' '.join(filter(None, [course_text_blob, ' '.join(supporting_excerpts)])).lower()
    if _RE_ANY_DISC.search(combined_rule_text):
        any_discipline = True
    if _RE_CONVERSION.search(combined_rule_text):
        conversion_course = True
    if _RE_CASE_BY_CASE.search(combined_rule_text):
        case_by_case = True
    if not work_experience and _RE_WORK_EXP.search(combined_rule_text):
        work_experience = 'Relevant work experience noted in official entry requirements'
    if not portfolio_req and _RE_PORTFOLIO.search(combined_rule_text):
        portfolio_req = 'Portfolio / creative submission may be required'

    # Program title / subject_area baseline signal (lowest precedence, explicitly tagged as title-inferred)
    title_subjects = []
    for raw_label in (course.subject_area, course.specialization, course.name):
        if raw_label:
            norm = normalize_subject(raw_label)
            if norm.get('canonical_name') and norm['canonical_name'] not in title_subjects:
                title_subjects.append(norm['canonical_name'])
            for subj in _extract_candidate_subjects_from_text(raw_label):
                if subj not in title_subjects:
                    title_subjects.append(subj)

    is_explicit_rule = bool(reqs or course.academic_background_requirements or course.subject_prerequisites or any_discipline or conversion_course)

    result = {
        'is_explicit_rule': is_explicit_rule,
        'verified_rule': verified_rule and is_explicit_rule,
        'accepted_subjects': accepted_subjects,
        'related_subjects': related_subjects,
        'title_subjects': title_subjects,
        'any_discipline': any_discipline,
        'conversion_course': conversion_course,
        'case_by_case': case_by_case,
        'required_modules': '; '.join(dict.fromkeys(m.strip() for m in required_modules if m and m.strip())),
        'work_experience': work_experience,
        'portfolio_requirement': portfolio_req,
        'min_bachelor_duration': min_duration,
        'supporting_excerpts': supporting_excerpts[:2],
        'source_urls': list(dict.fromkeys(u for u in source_urls if u)),
        'evidence_ids': evidence_ids,
    }
    if len(_COURSE_SUBJECT_RULE_CACHE) >= 16384:
        _COURSE_SUBJECT_RULE_CACHE.clear()
    _COURSE_SUBJECT_RULE_CACHE[cache_key] = result
    return dict(result)


def evaluate_subject_match(student_profile, course, academic_requirements=None) -> dict:
    """
    Evaluate Master's subject/major compatibility for a student profile and course.
    Returns structured explainable result dict.
    """
    if student_profile is None or student_profile.study_level != 'masters':
        return {
            'applies': False,
            'category': '',
            'category_label': '',
            'subject_status': 'not_applicable',
            'score': 0,
            'explanation': [],
            'additional_requirements': [],
            'evidence_sources': [],
            'evidence_rule_ids': [],
        }

    rules = extract_course_subject_rules(course, academic_requirements=academic_requirements)
    raw_student_subj = (student_profile.bachelor_subject_raw or '').strip()

    # Case D: Student with Bachelor's CGPA + Year did NOT enter Subject / Major
    if not raw_student_subj:
        return {
            'applies': True,
            'category': MATCH_SUBJECT_NOT_PROVIDED,
            'category_label': MATCH_CATEGORY_LABELS[MATCH_SUBJECT_NOT_PROVIDED],
            'subject_status': 'not_provided',
            'score': 50,
            'explanation': [
                "Academic match is based on your Bachelor's CGPA because Subject / Major was left optional.",
                "Add your Bachelor's Subject / Major in My Profile to prioritize subject-aligned Master's programs.",
            ],
            'additional_requirements': [
                x for x in (rules['work_experience'], rules['portfolio_requirement'], rules['required_modules']) if x
            ],
            'evidence_sources': rules['source_urls'],
            'evidence_rule_ids': rules['evidence_ids'],
        }

    student_norm = normalize_subject(raw_student_subj)
    student_canon = student_norm.get('canonical_name') or student_norm.get('normalized') or raw_student_subj
    student_disc = student_norm.get('discipline') or ''
    student_related = set(student_norm.get('related_disciplines') or [])
    student_cluster = _cluster_for_subject(student_canon)

    additional_notes = []
    if rules['work_experience']:
        additional_notes.append(rules['work_experience'])
    if rules['portfolio_requirement']:
        additional_notes.append(rules['portfolio_requirement'])
    if rules['required_modules']:
        additional_notes.append(f"Prerequisite modules/background: {rules['required_modules']}")

    target_subjects = rules['accepted_subjects'] or rules['title_subjects']
    target_set = set(target_subjects)
    related_set = set(rules['related_subjects'])

    # Expand cognate related set from taxonomy for subjects explicitly listed on the course
    cognate_from_course = set()
    for t_subj in target_subjects:
        t_norm = normalize_subject(t_subj)
        cognate_from_course.update(t_norm.get('related_disciplines') or [])

    explanation = []
    category = MATCH_NEEDS_VERIFICATION
    subject_status = 'needs_verification'
    score = 45

    is_exact_subject = student_canon in target_set
    # Strong computing-to-computing core overlap (CSE <-> CS / CSIT / Software Eng / AI / Cybersecurity)
    # unless the course explicitly placed the student's field only in related_disciplines (e.g. Data Science)
    core_computing = {
        'Computer Science',
        'Computer Science and Engineering',
        'Computer Science and Information Technology',
        'Software Engineering',
        'Artificial Intelligence',
        'Cybersecurity',
    }
    is_core_cs_pair = (
        student_canon not in related_set
        and student_canon in core_computing
        and bool(target_set & core_computing)
    )

    is_explicit_related = (student_canon in related_set) or (student_canon in cognate_from_course) or bool(student_related & target_set)

    # 1. Exact or direct Computing core match
    if is_exact_subject or is_core_cs_pair:
        if additional_notes:
            category = MATCH_POTENTIAL_ADDITIONAL
            subject_status = 'conditional'
            score = 84
            explanation.append(
                f"Your Bachelor's major ({student_canon}) aligns directly with {course.name}, subject to additional entry requirements ({'; '.join(additional_notes)})."
            )
        else:
            category = MATCH_STRONG
            subject_status = 'met'
            score = 100 if is_exact_subject else 94
            source_note = 'published course requirements' if rules['is_explicit_rule'] else 'program discipline'
            explanation.append(
                f"Strong academic match: your Bachelor's in {student_canon} aligns directly with {course.name} ({source_note})."
            )

    # 2. Explicitly Any Discipline / Conversion Course
    elif rules['conversion_course'] or rules['any_discipline']:
        if additional_notes:
            category = MATCH_POTENTIAL_ADDITIONAL
            subject_status = 'conditional'
            score = 78
            explanation.append(
                f"{course.name} is published as open to {'non-specialist conversion graduates' if rules['conversion_course'] else 'applicants from any discipline'}, with additional conditions: {'; '.join(additional_notes)}."
            )
        else:
            category = MATCH_RELATED
            subject_status = 'met'
            score = 82
            explanation.append(
                f"{course.name} accepts {'graduates from any undergraduate discipline' if rules['any_discipline'] else 'applicants via a conversion pathway'} — suitable for a {student_canon} background."
            )

    # 3. Cognate / Related Subject Match
    elif is_explicit_related:
        # Enforce strict cluster sanity check (never promote non-engineering to Civil/Mech Engineering)
        target_clusters = {_cluster_for_subject(ts) for ts in target_subjects if _cluster_for_subject(ts)}
        cluster_ok = True
        if student_cluster and target_clusters:
            allowed_clusters = CLUSTER_COMPATIBILITY.get(student_cluster, {student_cluster})
            cluster_ok = bool(target_clusters & allowed_clusters)

        if cluster_ok:
            if additional_notes or rules['case_by_case']:
                category = MATCH_POTENTIAL_ADDITIONAL
                subject_status = 'conditional'
                score = 74
                explanation.append(
                    f"Related subject ({student_canon}) may be considered for {course.name}; additional conditions apply: {'; '.join(additional_notes or ['case-by-case review'])}."
                )
            else:
                category = MATCH_RELATED
                subject_status = 'met'
                score = 80
                explanation.append(
                    f"Related subject match: {student_canon} is a cognate discipline for {course.name} (accepted focus: {', '.join(target_subjects[:3])})."
                )
        else:
            category = MATCH_NOT_ELIGIBLE
            subject_status = 'unmet'
            score = 10
            explanation.append(
                f"Background mismatch: {course.name} requires {', '.join(target_subjects[:3]) or 'a specific specialist background'}, which does not match {student_canon}."
            )

    # 4. Strict Specialist Mismatch Check (prevent CSE -> Civil Engineering/Nursing, or BBA -> MSc CS/EEE)
    elif target_subjects:
        target_clusters = {_cluster_for_subject(ts) for ts in target_subjects if _cluster_for_subject(ts)}
        target_discs = {
            normalize_subject(ts).get('discipline')
            for ts in target_subjects
            if normalize_subject(ts).get('discipline')
        }
        same_family = bool(
            student_disc
            and target_discs
            and bool(DISCIPLINE_RELATION_FAMILIES.get(student_disc, {student_disc}) & target_discs)
        )
        cluster_compatible = False
        if student_cluster and target_clusters:
            allowed_clusters = CLUSTER_COMPATIBILITY.get(student_cluster, {student_cluster})
            cluster_compatible = bool(target_clusters & allowed_clusters)

        if target_clusters and student_cluster and not cluster_compatible:
            category = MATCH_NOT_ELIGIBLE
            subject_status = 'unmet'
            score = 5
            explanation.append(
                f"Subject requirement mismatch: {course.name} expects prior study in {', '.join(target_subjects[:3])}, whereas your profile lists {student_canon}."
            )
        elif not same_family and student_disc and target_discs:
            category = MATCH_NOT_ELIGIBLE
            subject_status = 'unmet'
            score = 8
            explanation.append(
                f"Subject mismatch: {course.name} belongs to {', '.join(sorted(target_discs))}, while your Bachelor's major is {student_canon} ({student_disc})."
            )
        elif rules['case_by_case'] or additional_notes:
            category = MATCH_POTENTIAL_ADDITIONAL
            subject_status = 'conditional'
            score = 62
            explanation.append(
                f"Your background ({student_canon}) may require departmental assessment or extra conditions ({'; '.join(additional_notes or ['case-by-case review'])})."
            )
        else:
            category = MATCH_NEEDS_VERIFICATION
            subject_status = 'needs_verification'
            score = 48
            explanation.append(
                f"Published subject prerequisites for {course.name} ({', '.join(target_subjects[:3])}) require manual verification against your {student_canon} transcript."
            )

    # 5. No verified subject metadata & unparsed title
    else:
        category = MATCH_NEEDS_VERIFICATION
        subject_status = 'needs_verification'
        score = 42
        explanation.append(
            f"Detailed Bachelor's subject prerequisites for {course.name} are not yet verified from the official page; confirm directly with the university."
        )

    if student_norm.get('confidence') == 'custom' and category != MATCH_NOT_ELIGIBLE:
        explanation.append(
            f"Your entered major '{raw_student_subj}' was evaluated conservatively as a custom discipline — verify exact prerequisite modules on the official course page."
        )

    return {
        'applies': True,
        'student_subject_raw': raw_student_subj,
        'student_subject_normalized': student_canon,
        'student_discipline': student_disc,
        'student_match_confidence': student_norm.get('confidence', ''),
        'category': category,
        'category_label': MATCH_CATEGORY_LABELS[category],
        'subject_status': subject_status,
        'score': score,
        'accepted_subjects': target_subjects[:6],
        'any_discipline': rules['any_discipline'],
        'conversion_course': rules['conversion_course'],
        'is_explicit_rule': rules['is_explicit_rule'],
        'additional_requirements': additional_notes,
        'explanation': explanation,
        'evidence_sources': rules['source_urls'],
        'evidence_rule_ids': rules['evidence_ids'],
    }
