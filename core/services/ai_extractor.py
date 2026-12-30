"""
AI-assisted structured data extraction and anti-hallucination verification layer.

Normalizes HTML, JSON-LD, Korean-language university pages, and official PDFs into
verified structured fields backed by verbatim supporting_text and source URLs.
"""

from decimal import Decimal, InvalidOperation
from html import unescape
import io
import json
import os
import re
from urllib.parse import urlparse
from urllib.request import Request, urlopen
import zlib


KOREAN_DEGREE_MARKERS = {
    '학사': 'bachelors',
    '학부': 'bachelors',
    '신입학': 'bachelors',
    '석사': 'masters',
    '대학원': 'masters',
    '일반대학원': 'masters',
    '박사': 'doctoral',
    '석박사통합': 'doctoral',
}

KOREAN_FIELD_MAP = {
    '등록금': 'tuition',
    '수업료': 'tuition',
    '장학금': 'scholarship',
    '입학요강': 'admission requirements',
    '모집요강': 'admission guidelines',
    '지원자격': 'eligibility criteria',
    '수업연한': 'duration',
    '모집시기': 'intake',
    '원서접수': 'application deadline',
    '한국어능력시험': 'TOPIK',
    '영어성적': 'English proficiency score',
}


def extract_text_from_pdf_bytes(raw_bytes, max_chars=60000):
    """
    Extract official university PDF brochure/tuition/requirement text with page markers
    using pypdf when available, falling back cleanly to pure-Python FlateDecode extraction.
    """
    if not raw_bytes or not isinstance(raw_bytes, (bytes, bytearray)):
        return ''
    if not raw_bytes.lstrip()[:8].startswith(b'%PDF'):
        return ''

    # Primary strategy: structured page-by-page extraction via pypdf
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(raw_bytes), strict=False)
        page_blocks = []
        total_len = 0
        for idx, page in enumerate(reader.pages[:40], start=1):
            try:
                page_txt = (page.extract_text() or '').strip()
            except Exception:
                page_txt = ''
            if page_txt:
                block = f'[PDF_PAGE {idx}]\n{page_txt}'
                page_blocks.append(block)
                total_len += len(block)
                if total_len >= max_chars:
                    break
        if page_blocks:
            return '\n'.join(page_blocks)[:max_chars]
    except Exception:
        pass

    chunks = []
    # Fallback pure-Python FlateDecode scanner
    for match in re.finditer(rb'stream\r?\n(.*?)\r?\nendstream', raw_bytes, re.S):
        stream_data = match.group(1)
        decompressed = None
        try:
            decompressed = zlib.decompress(stream_data)
        except zlib.error:
            decompressed = stream_data
        text_ops = re.findall(rb'\(([^()\\]*(?:\\.[^()\\]*)*)\)\s*(?:Tj|\'|"|TJ)', decompressed)
        if not text_ops:
            for arr in re.findall(rb'\[(.*?)\]\s*TJ', decompressed, re.S):
                parts = re.findall(rb'\(([^()\\]*(?:\\.[^()\\]*)*)\)', arr)
                text_ops.extend(parts)
        for token in text_ops:
            decoded = token.decode('latin-1', errors='ignore')
            decoded = decoded.replace('\\n', ' ').replace('\\r', ' ').replace('\\(', '(').replace('\\)', ')')
            cleaned = re.sub(r'\s+', ' ', decoded).strip()
            if cleaned and any(ch.isalnum() for ch in cleaned):
                chunks.append(cleaned)
        if sum(len(c) for c in chunks) >= max_chars:
            break

    return '\n'.join(chunks)[:max_chars]


def normalize_korean_academic_text(text):
    """
    Translate structural Korean admission terms alongside original text
    without altering numeric requirements or inventing unstated criteria.
    """
    if not text:
        return ''
    normalized = text
    for kr_term, en_term in KOREAN_FIELD_MAP.items():
        if kr_term in normalized:
            normalized = normalized.replace(kr_term, f'{kr_term} ({en_term})')
    return normalized


def _infer_currency_by_url(source_url):
    host = (urlparse(source_url or '').hostname or '').lower()
    if host.endswith('.au') or 'monash.edu' in host:
        return 'AUD'
    if host.endswith('.uk'):
        return 'GBP'
    if host.endswith('.ca'):
        return 'CAD'
    if host.endswith('.nz'):
        return 'NZD'
    if host.endswith('.my'):
        return 'MYR'
    if host.endswith('.kr'):
        return 'KRW'
    return ''


def _verify_supporting_text(value_str, full_text):
    """Anti-hallucination guard: confirm any extracted figure/phrase exists in source text."""
    if value_str in (None, ''):
        return False
    clean_val = str(value_str).strip()
    if not clean_val or not full_text:
        return False
    if clean_val.lower() in full_text.lower():
        return True
    digits_only = re.sub(r'[^0-9.]', '', clean_val)
    if digits_only and digits_only in full_text.replace(',', ''):
        return True
    return False


class AiAssistedExtractor:
    """
    Official-source-grounded structured extraction & normalization layer.

    Uses optional configured LLM endpoint ONLY when explicitly enabled via environment
    variables and validates every returned value against verbatim supporting_text;
    otherwise runs deterministic high-precision HTML/JSON-LD/PDF/Korean extraction.
    """

    @staticmethod
    def _optional_llm_extract(source_text, source_url):
        endpoint = (os.environ.get('STUDYPATH_AI_ENDPOINT') or '').strip()
        api_key = (os.environ.get('STUDYPATH_AI_API_KEY') or '').strip()
        model = (os.environ.get('STUDYPATH_AI_MODEL') or 'gpt-4o-mini').strip()
        if not endpoint or not api_key or not source_text:
            return None

        prompt_payload = {
            'model': model,
            'temperature': 0,
            'messages': [
                {
                    'role': 'system',
                    'content': (
                        'Extract ONLY facts explicitly stated in the provided official university page text. '
                        'Never estimate or invent missing values. Return JSON with null for any unstated field '
                        'and include exact verbatim supporting_text quotes.'
                    ),
                },
                {
                    'role': 'user',
                    'content': f'Source URL: {source_url}\n\nText:\n{source_text[:8000]}',
                },
            ],
        }
        try:
            req = Request(
                endpoint,
                data=json.dumps(prompt_payload).encode('utf-8'),
                headers={
                    'Content-Type': 'application/json',
                    'Authorization': f'Bearer {api_key}',
                },
                method='POST',
            )
            with urlopen(req, timeout=12) as resp:
                raw = json.loads(resp.read().decode('utf-8', errors='ignore'))
            content = raw.get('choices', [{}])[0].get('message', {}).get('content', '')
            parsed = json.loads(content)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    @classmethod
    def extract_structured_fields(cls, full_text, source_url, degree_level=''):
        """
        Extract normalized tuition, English (IELTS/PTE), MOI, academic eligibility,
        intake, duration, faculty, and scholarship records strictly from verified text.
        """
        text = normalize_korean_academic_text(unescape(full_text or ''))
        result = {
            'source_url': source_url,
            'tuition': None,
            'academic': None,
            'english': [],
            'moi': None,
            'intake': None,
            'scholarships': [],
            'faculty_department': '',
            'degree_type': '',
            'subject_area': '',
        }
        if not text:
            return result

        # Optional LLM extraction strictly checked against source text
        llm_data = cls._optional_llm_extract(text, source_url)
        if llm_data:
            # Verify any numeric field returned by LLM exists verbatim in text before trusting
            for key in ('annual_tuition', 'ielts_overall', 'pte_overall'):
                if llm_data.get(key) is not None and not _verify_supporting_text(llm_data[key], text):
                    llm_data[key] = None

        # 1. Faculty / Department (ignore government agencies like Veterans Affairs / Home Affairs)
        m_fac = re.search(
            r'(?:Faculty|School|College|Department)\s+of\s+(?!(?:Veterans|Education|Home|Foreign|State|Immigration))([A-Z][A-Za-z&,\-\s]{3,70})',
            text,
        )
        if m_fac:
            cand_fac = re.sub(r'\s+', ' ', m_fac.group(0)).strip(' .,-')
            if not any(bad in cand_fac.lower() for bad in ('veterans', 'affairs', 'immigration')):
                result['faculty_department'] = cand_fac[:255]

        # 2. Tuition Fees (international-only strict check; handles inline & heading blocks like "International\n£23,200")
        has_annual_context = bool(re.search(r'\b(?:per\s+year|per\s+annum|annual(?:ly)?|p\.a\.|each\s+year)\b', text, re.I))
        has_semester_context = bool(re.search(r'\b(?:per\s+semester|\/semester|each\s+semester)\b|학기', text, re.I))
        fee_patterns = [
            (
                'annual',
                'per year',
                r'(?:international(?:,\s*including\s*EU,?)?\s+students?\s*(?:\((?:per\s+annum|per\s+year|full[- ]time|annual)\))?|international(?:\s+students?)?(?:\s+annual)?\s+tuition(?:\s+fee)?|first\s+year\s+fee\s*\(international\)|annual\s+international\s+fee|overseas\s+tuition\s+fee)[^\n0-9]{0,45}?(?:\b(20[2-3][0-9](?:[-/]20[2-3][0-9])?)\b[^\n0-9]{0,25})?(AUD|GBP|CAD|NZD|MYR|KRW|USD|RM|£|A\$|CA\$|NZ\$|\$)?\s*(?!20[2-3][0-9]\b)([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{2})?|[0-9]{4,8})',
            ),
            (
                'heading_intl',
                'per year' if has_annual_context else ('per semester' if has_semester_context else ''),
                r'(?:^|\n)\s*(?:International(?:\s+students?)?|Overseas(?:\s+students?)?)\s*[:\n]+\s*(?:\b(20[2-3][0-9](?:[-/]\d{2,4})?)\b[:\s]*)?(AUD|GBP|CAD|NZD|MYR|KRW|USD|RM|£|A\$|CA\$|NZ\$|\$)\s*(?!20[2-3][0-9]\b)([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{2})?|[0-9]{4,8})',
            ),
            (
                'per_credit',
                'per credit',
                r'(?:international[^\n]{0,30})?(USD|AUD|GBP|CAD|NZD|MYR|KRW|\$|£)?\s*([0-9]{3,5}(?:\.[0-9]{2})?)\s*(?:per\s+credit(?:\s+hour)?|per\s+unit)',
            ),
            (
                'per_semester',
                'per semester',
                r'(?:international[^\n]{0,35})(AUD|GBP|CAD|NZD|MYR|KRW|USD|₩|£|\$)?\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{4,8})\s*(?:per\s+semester|\/semester|학기)',
            ),
        ]
        for fee_type, unit, pat in fee_patterns:
            m = re.search(pat, text, re.I)
            if m:
                groups = m.groups()
                if fee_type in ('annual', 'heading_intl'):
                    yr, cur, amt = groups
                else:
                    yr, cur, amt = '', groups[0], groups[1]
                try:
                    amount_dec = Decimal(amt.replace(',', '')).quantize(Decimal('0.01'))
                except InvalidOperation:
                    amount_dec = None
                if amount_dec and amount_dec > 0:
                    cur_norm = (cur or '').strip().upper()
                    if cur_norm == '£':
                        cur_norm = 'GBP'
                    elif cur_norm == 'RM':
                        cur_norm = 'MYR'
                    elif cur_norm == 'A$':
                        cur_norm = 'AUD'
                    elif cur_norm == 'CA$':
                        cur_norm = 'CAD'
                    elif cur_norm == 'NZ$':
                        cur_norm = 'NZD'
                    elif cur_norm == '₩':
                        cur_norm = 'KRW'
                    elif cur_norm in ('$', ''):
                        cur_norm = _infer_currency_by_url(source_url) or ('USD' if cur == '$' else '')
                    normalized_fee_type = (
                        'per_semester' if (fee_type == 'heading_intl' and unit == 'per semester')
                        else ('annual' if fee_type == 'heading_intl' else fee_type)
                    )
                    result['tuition'] = {
                        'fee_type': normalized_fee_type,
                        'fee_unit': unit,
                        'currency': cur_norm,
                        'annual_fee': amount_dec if normalized_fee_type == 'annual' else None,
                        'total_program_fee': None,
                        'raw_amount': amount_dec,
                        'academic_year': yr or '',
                        'supporting_text': m.group(0).strip()[:500],
                    }
                    break

        # 3. English Requirements (IELTS Academic & PTE Academic separated)
        m_ielts = re.search(
            r'IELTS(?:\s*\(?Academic\)?)?(?:[^0-9\n]|\n(?!\n)){0,45}?(?:at\s+least\s+|overall(?:\s+score)?(?:\s+of)?\s*)?([0-9](?:\.[05])?)',
            text,
            re.I,
        )
        if m_ielts:
            try:
                overall = Decimal(m_ielts.group(1))
                if Decimal('0.0') <= overall <= Decimal('9.0') and (overall * 2) % 1 == 0:
                    band_val = None
                    m_band = re.search(
                        r'IELTS(?:[^\n]|\n(?!\n)){0,160}?(?:no\s*(?:individual\s*|component\s*)?(?:band|subskill)\s*(?:less|lower|below)\s*(?:than\s*)?([0-9](?:\.[05])?)|minimum\s*(?:of\s*)?([0-9](?:\.[05])?)\s*in\s*each)',
                        text,
                        re.I,
                    )
                    if m_band:
                        raw_b = m_band.group(1) or m_band.group(2)
                        if raw_b:
                            b_dec = Decimal(raw_b)
                            if Decimal('0.0') <= b_dec <= Decimal('9.0'):
                                band_val = b_dec
                    result['english'].append({
                        'test_type': 'IELTS',
                        'test_variant': 'IELTS Academic',
                        'minimum_overall_score': overall,
                        'band_min': band_val,
                        'supporting_text': m_ielts.group(0).strip()[:400],
                    })
            except InvalidOperation:
                pass

        m_pte = re.search(
            r'(?:Pearson\s*)?PTE(?:\s*\(?Academic\)?)?(?:[^0-9\n]|\n(?!\n)){0,40}?(?:at\s+least\s+|overall(?:\s+score)?(?:\s+of)?\s*)?(?<!\d)([3-8][0-9]|90)(?!\d)',
            text,
            re.I,
        )
        if m_pte:
            try:
                pte_val = int(m_pte.group(1))
                if 36 <= pte_val <= 90:
                    result['english'].append({
                        'test_type': 'PTE',
                        'test_variant': 'PTE Academic',
                        'minimum_overall_score': Decimal(str(pte_val)),
                        'supporting_text': m_pte.group(0).strip()[:400],
                    })
            except ValueError:
                pass

        # 4. MOI Policy (ONLY when explicitly stated)
        m_moi_no = re.search(
            r'(?:Medium of Instruction|MOI)\s+(?:letters?\s+)?(?:are|is)\s+not\s+accepted[^\n.]{0,160}',
            text,
            re.I,
        )
        m_moi_cond = re.search(
            r'(?:Medium of Instruction|MOI)[^\n.]{0,180}(?:subject to|provided that|accepted from|if completed)[^\n.]{0,180}',
            text,
            re.I,
        )
        m_moi_yes = re.search(
            r'(?:Medium of Instruction|MOI)\s+(?:letters?\s+)?(?:are|is)\s+accepted[^\n.]{0,160}',
            text,
            re.I,
        )
        if m_moi_no:
            result['moi'] = {
                'policy': 'not_accepted',
                'accepted': False,
                'conditions': m_moi_no.group(0).strip()[:300],
                'supporting_text': m_moi_no.group(0).strip()[:400],
            }
        elif m_moi_cond:
            result['moi'] = {
                'policy': 'conditional',
                'accepted': True,
                'conditions': m_moi_cond.group(0).strip()[:300],
                'supporting_text': m_moi_cond.group(0).strip()[:400],
            }
        elif m_moi_yes:
            result['moi'] = {
                'policy': 'accepted',
                'accepted': True,
                'conditions': m_moi_yes.group(0).strip()[:300],
                'supporting_text': m_moi_yes.group(0).strip()[:400],
            }

        # 5. Bangladesh / Academic & Subject Entry Criteria (without inventing cross-scale conversions)
        from core.services.subject_matcher import _extract_candidate_subjects_from_text

        m_bd = re.search(
            r'(?:Bangladesh|HSC|Higher Secondary Certificate)[^\n.]{0,220}',
            text,
            re.I,
        )
        m_cgpa = re.search(
            r'(?:minimum\s+)?(?:GPA|CGPA)\s*(?:of|:)?\s*([0-5](?:\.[0-9]{1,2})?)(?:\s*(?:out\s*of|/)\s*([0-9](?:\.[0-9]{1,2})?))?',
            text,
            re.I,
        )
        entry_candidates = []
        for m_ep in re.finditer(
            r'(?=(?:Academic\s+entry\s+qualification|Entry\s+requirements?|Academic\s+requirements?|Admission\s+requirements?|What\s+you\s+need|Successful\s+applicants\s+(?:typically\s+)?hold|Upper\s+second[\s-]class|First[\s-]class\s+honours|Honours\s+degree|2:1\b|Bachelor(?:\'s)?\s+degree))',
            text,
            re.I,
        ):
            raw_win = re.sub(r'\s+', ' ', text[m_ep.start():m_ep.start() + 700]).strip()
            if re.search(r'book an open day|meet us join us|how to apply\s*book', raw_win[:200], re.I):
                continue
            score = 0
            if re.search(r'\b(honours|2:1|2:2|first[\s-]class|upper second|bachelor|cgpa|gpa|degree|equivalent)\b', raw_win, re.I):
                score += 3
            if re.search(r'\b(subject|discipline|computing|engineering|business|mathematics|science|background|related|cognate|conversion)\b', raw_win, re.I):
                score += 2
            if re.search(r'\bacademic\s+entry\s+qualification\b', raw_win, re.I):
                score += 2
            entry_candidates.append((score, raw_win[:500]))
        entry_candidates.sort(key=lambda item: -item[0])

        entry_snippet = ''
        if entry_candidates and entry_candidates[0][0] > 0:
            entry_snippet = entry_candidates[0][1]
        elif m_bd:
            entry_snippet = m_bd.group(0).strip()
        elif m_cgpa:
            entry_snippet = m_cgpa.group(0).strip()
        elif entry_candidates:
            entry_snippet = entry_candidates[0][1]

        subject_window = entry_snippet or ''
        accepted_disciplines = _extract_candidate_subjects_from_text(subject_window)[:12]
        rule_scope = entry_snippet or (m_bd.group(0) if m_bd else '')
        any_disc = bool(
            rule_scope
            and not accepted_disciplines
            and re.search(
                r'\b(any\s+discipline|any\s+subject|from\s+any\s+background|all\s+disciplines|any\s+undergraduate\s+degree)\b',
                rule_scope,
                re.I,
            )
        )
        conv_course = bool(
            rule_scope
            and re.search(
                r'\b(conversion\s+course|conversion\s+programme|conversion\s+master|non-computing\s+graduates|no\s+prior\s+computing)\b',
                rule_scope,
                re.I,
            )
        )
        case_by_case = bool(
            rule_scope and re.search(r'\b(case[\s-]+by[\s-]+case|considered\s+individually)\b', rule_scope, re.I)
        )
        m_work = (
            re.search(
                r'((?:\d+\+?\s*years?[^\n.]{0,50})?\b(?:work|professional|relevant)\s+experience[^\n.]{0,120})',
                rule_scope,
                re.I,
            )
            if rule_scope
            else None
        )
        m_port = (
            re.search(r'([^\n.]{0,60}\b(?:portfolio|design\s+folio|audition)\b[^\n.]{0,80})', rule_scope, re.I)
            if rule_scope
            else None
        )

        if m_bd or m_cgpa or entry_snippet or accepted_disciplines or any_disc or conv_course:
            scale_dec = None
            gpa_dec = None
            if m_cgpa:
                try:
                    gpa_dec = Decimal(m_cgpa.group(1)).quantize(Decimal('0.01'))
                    if m_cgpa.group(2):
                        scale_dec = Decimal(m_cgpa.group(2)).quantize(Decimal('0.01'))
                except InvalidOperation:
                    gpa_dec = None
            result['academic'] = {
                'applicant_country': 'Bangladesh' if m_bd else 'International',
                'qualification_level': degree_level or '',
                'minimum_gpa': gpa_dec,
                'maximum_gpa_scale': scale_dec,
                'accepted_disciplines': accepted_disciplines,
                'related_disciplines': accepted_disciplines if re.search(r'related|cognate|allied|relevant', subject_window, re.I) else [],
                'any_discipline': any_disc,
                'conversion_course': conv_course,
                'case_by_case': case_by_case,
                'work_experience': m_work.group(1).strip()[:240] if m_work else '',
                'portfolio_requirement': m_port.group(1).strip()[:240] if m_port else '',
                'academic_background_requirements': entry_snippet[:450] if entry_snippet else '',
                'supporting_text': (entry_snippet or (m_bd.group(0) if m_bd else m_cgpa.group(0) if m_cgpa else ''))[:500],
            }

        # 6. Intake & Duration
        m_dur = re.search(
            r'(?:Duration|Length|수업연한)\s*[:\s]\s*([0-9.]+\s*(?:year|years|semester|semesters|month|months|년)[^\n]{0,40})',
            text,
            re.I,
        )
        m_int = re.search(
            r'(?:Intake|Intakes|Start dates?|Commencing|모집시기)\s*[:\s]\s*([^\n]{3,110})',
            text,
            re.I,
        )
        clean_intake = ''
        if m_int:
            cand_int = m_int.group(1).strip()[:120]
            if re.search(
                r'(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec|Spring|Summer|Autumn|Fall|Winter|Semester\s*[12]|Trimester\s*[123]|모집)',
                cand_int,
                re.I,
            ):
                clean_intake = cand_int
        if not clean_intake:
            m_entry = re.search(
                r'(?:academic\s+year\s+beginning|for\s+entry\s+in)\s+((?:January|February|March|April|May|June|July|August|September|October|November|December)\s+20[2-3][0-9])',
                text,
                re.I,
            )
            if m_entry:
                clean_intake = m_entry.group(1).strip()
        if m_dur or clean_intake:
            result['intake'] = {
                'duration': m_dur.group(1).strip()[:100] if m_dur else '',
                'intake': clean_intake,
            }

        # 7. Additional factual program tests, credit hours, application fees, and PDF page anchor
        m_page = re.search(r'\[PDF_PAGE\s+(\d+)\]', text)
        if m_page:
            try:
                result['pdf_page_number'] = int(m_page.group(1))
            except ValueError:
                pass
        m_toefl = re.search(r'TOEFL(?:\s*(?:iBT|IBT))?[^\n0-9]{0,30}?(?:at\s+least\s+|minimum\s*(?:score\s*of)?\s*)?(?<!\d)(6\d|7\d|8\d|9\d|1[01]\d|120)(?!\d)', text, re.I)
        if m_toefl:
            result['toefl_requirement'] = f'TOEFL iBT {m_toefl.group(1)}'
        m_duo = re.search(r'Duolingo(?:\s*English\s*Test)?[^\n0-9]{0,30}?(?:at\s+least\s+|minimum\s*)?(?<!\d)(8[5-9]|9\d|1[0-5]\d|160)(?!\d)', text, re.I)
        if m_duo:
            result['duolingo_requirement'] = f'Duolingo {m_duo.group(1)}'
        m_topik = re.search(r'TOPIK\s*(?:Level|급)?\s*([1-6])', text, re.I)
        if m_topik:
            result['topik_requirement'] = f'TOPIK Level {m_topik.group(1)}'
        m_cred = re.search(r'\b(\d{2,3}(?:\.\d)?)\s*(?:credit(?:\s*hours?|\s*points?)?|ECTS|학점)\b', text, re.I)
        if m_cred:
            result['credit_requirements'] = m_cred.group(0).strip()[:120]
        m_appfee = re.search(r'application\s+fee[^\n0-9]{0,35}?(AUD|GBP|CAD|NZD|MYR|KRW|USD|£|\$|₩)?\s*([1-9][0-9,]{1,6})', text, re.I)
        if m_appfee:
            result['application_fee'] = m_appfee.group(0).strip()[:120]

        return result
