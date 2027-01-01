import csv
import io
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction

from .course_discovery import resolve_field_policy
from .models import Course, CourseChangeHistory, POLICY_LOCKED, SyncSettings

MAX_CSV_FILE_SIZE_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_CSV_ROWS = 2000

CSV_TEMPLATE_COLUMNS = [
    'course_name',
    'program_code',
    'degree_level',
    'tuition_fee',
    'currency',
    'tuition_academic_year',
    'tuition_fee_period',
    'duration',
    'intake',
    'min_ielts_overall',
    'min_ielts_listening',
    'min_ielts_reading',
    'min_ielts_writing',
    'min_ielts_speaking',
    'min_gpa_cgpa',
    'grading_scale',
    'academic_background_requirements',
    'scholarship_details',
    'official_source_url',
    'verification_date',
    'is_demo',
    'is_active',
]

HEADER_ALIASES = {
    'course_name': 'course_name',
    'name': 'course_name',
    'course': 'course_name',
    'course title': 'course_name',
    'program_name': 'course_name',
    'program name': 'course_name',
    'program_code': 'program_code',
    'program code': 'program_code',
    'course_code': 'program_code',
    'course code': 'program_code',
    'code': 'program_code',
    'cricos_code': 'program_code',
    'ucas_code': 'program_code',
    'degree_level': 'degree_level',
    'degree level': 'degree_level',
    'degree': 'degree_level',
    'level': 'degree_level',
    'program_level': 'degree_level',
    'tuition_fee': 'tuition_fee',
    'tuition fee': 'tuition_fee',
    'tuition': 'tuition_fee',
    'annual_tuition_fee': 'tuition_fee',
    'fee': 'tuition_fee',
    'currency': 'currency',
    'tuition_academic_year': 'tuition_academic_year',
    'tuition academic year': 'tuition_academic_year',
    'academic_year': 'tuition_academic_year',
    'academic year': 'tuition_academic_year',
    'fee_year': 'tuition_academic_year',
    'tuition_fee_period': 'tuition_fee_period',
    'fee_period': 'tuition_fee_period',
    'fee period': 'tuition_fee_period',
    'duration': 'duration',
    'intake': 'intake',
    'intakes': 'intake',
    'min_ielts_overall': 'min_ielts_overall',
    'minimum ielts overall': 'min_ielts_overall',
    'ielts_overall': 'min_ielts_overall',
    'ielts overall': 'min_ielts_overall',
    'ielts': 'min_ielts_overall',
    'min_ielts_listening': 'min_ielts_listening',
    'ielts_listening': 'min_ielts_listening',
    'min_ielts_reading': 'min_ielts_reading',
    'ielts_reading': 'min_ielts_reading',
    'min_ielts_writing': 'min_ielts_writing',
    'ielts_writing': 'min_ielts_writing',
    'min_ielts_speaking': 'min_ielts_speaking',
    'ielts_speaking': 'min_ielts_speaking',
    'min_gpa_cgpa': 'min_gpa_cgpa',
    'minimum gpa / cgpa': 'min_gpa_cgpa',
    'minimum_gpa_cgpa': 'min_gpa_cgpa',
    'min_gpa': 'min_gpa_cgpa',
    'min_cgpa': 'min_gpa_cgpa',
    'gpa_cgpa': 'min_gpa_cgpa',
    'grading_scale': 'grading_scale',
    'grading scale': 'grading_scale',
    'scale': 'grading_scale',
    'gpa_scale': 'grading_scale',
    'academic_background_requirements': 'academic_background_requirements',
    'academic background': 'academic_background_requirements',
    'academic_background': 'academic_background_requirements',
    'academic_requirements': 'academic_background_requirements',
    'scholarship_details': 'scholarship_details',
    'scholarship': 'scholarship_details',
    'scholarships': 'scholarship_details',
    'official_source_url': 'official_source_url',
    'source_url': 'official_source_url',
    'official_url': 'official_source_url',
    'url': 'official_source_url',
    'verification_date': 'verification_date',
    'verified_date': 'verification_date',
    'last_verified_date': 'verification_date',
    'is_demo': 'is_demo',
    'demo': 'is_demo',
    'is_active': 'is_active',
    'active': 'is_active',
}

UNKNOWN_PLACEHOLDER_TOKENS = {'n/a', 'na', 'none', 'null', 'unknown', 'tbd', '-', '--'}

REQUIREMENT_TEMPLATE_FIELDS = (
    'min_ielts_overall',
    'min_ielts_listening',
    'min_ielts_reading',
    'min_ielts_writing',
    'min_ielts_speaking',
    'min_gpa_cgpa',
    'grading_scale',
    'academic_background_requirements',
    'official_source_url',
    'verification_date',
)


def build_csv_template_bytes():
    """Return UTF-8 BOM CSV bytes containing the official import template header."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_TEMPLATE_COLUMNS)
    return ('\ufeff' + buffer.getvalue()).encode('utf-8')


def _col_letter(idx):
    out = ''
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def build_missing_courses_xlsx_bytes(courses_queryset, limit=500):
    """Build a valid Excel (.xlsx) workbook of courses with missing data using Python stdlib only."""
    from xml.sax.saxutils import escape as xml_escape

    rows = [CSV_TEMPLATE_COLUMNS]
    for c in courses_queryset.select_related('university')[:limit]:
        rows.append([
            c.name or '',
            c.program_code or '',
            c.degree_level or '',
            str(c.tuition_fee) if c.tuition_fee is not None else '',
            c.currency or '',
            c.tuition_academic_year or '',
            c.tuition_fee_period or '',
            c.duration or '',
            c.intake or '',
            str(c.min_ielts_overall) if c.min_ielts_overall is not None else '',
            str(c.min_ielts_listening) if c.min_ielts_listening is not None else '',
            str(c.min_ielts_reading) if c.min_ielts_reading is not None else '',
            str(c.min_ielts_writing) if c.min_ielts_writing is not None else '',
            str(c.min_ielts_speaking) if c.min_ielts_speaking is not None else '',
            str(c.min_gpa_cgpa) if c.min_gpa_cgpa is not None else '',
            c.grading_scale or '',
            c.academic_background_requirements or '',
            c.scholarship_details or '',
            c.official_source_url or '',
            c.verification_date.isoformat() if c.verification_date else '',
            'FALSE' if not c.is_demo else 'TRUE',
            'TRUE' if c.is_active else 'FALSE',
        ])

    row_xml_parts = []
    for r_idx, row_vals in enumerate(rows, start=1):
        cell_parts = []
        for c_idx, val in enumerate(row_vals):
            ref = f'{_col_letter(c_idx)}{r_idx}'
            cell_parts.append(f'<c r="{ref}" t="inlineStr"><is><t>{xml_escape(str(val))}</t></is></c>')
        row_xml_parts.append(f'<row r="{r_idx}">{"".join(cell_parts)}</row>')

    sheet1 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        f'{"".join(row_xml_parts)}'
        '</sheetData></worksheet>'
    )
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
        '<sheets><sheet name="Missing_Courses_Data" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('[Content_Types].xml', content_types)
        zf.writestr('_rels/.rels', rels)
        zf.writestr('xl/workbook.xml', workbook)
        zf.writestr('xl/_rels/workbook.xml.rels', wb_rels)
        zf.writestr('xl/worksheets/sheet1.xml', sheet1)
    return buf.getvalue()


def _xlsx_col_index(cell_ref):
    letters = ''.join(ch for ch in (cell_ref or '') if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord('A') + 1)
    return max(0, idx - 1)


def _xlsx_bytes_to_csv_text(raw_bytes):
    """Convert first sheet of an uploaded .xlsx workbook to UTF-8 CSV text using Python stdlib only."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise ValidationError('Invalid Excel (.xlsx) workbook file.') from exc

    with zf:
        shared_strings = []
        if 'xl/sharedStrings.xml' in zf.namelist():
            root = ET.fromstring(zf.read('xl/sharedStrings.xml'))
            for si in root.findall('{*}si'):
                parts = [t.text or '' for t in si.iter() if t.tag.endswith('}t')]
                shared_strings.append(''.join(parts))

        sheet_names = sorted(
            name for name in zf.namelist() if name.startswith('xl/worksheets/sheet') and name.endswith('.xml')
        )
        if not sheet_names:
            raise ValidationError('No worksheet found inside the uploaded Excel (.xlsx) file.')

        sheet_root = ET.fromstring(zf.read(sheet_names[0]))
        buf = io.StringIO()
        writer = csv.writer(buf)
        row_count = 0
        for row_el in sheet_root.findall('.//{*}sheetData/{*}row'):
            cells = {}
            max_idx = -1
            for cell in row_el.findall('{*}c'):
                ref = cell.attrib.get('r', '')
                idx = _xlsx_col_index(ref) if ref else (max_idx + 1)
                max_idx = max(max_idx, idx)
                c_type = cell.attrib.get('t', '')
                val = ''
                if c_type == 'inlineStr':
                    val = ''.join(t.text or '' for t in cell.iter() if t.tag.endswith('}t'))
                else:
                    v_el = cell.find('{*}v')
                    if v_el is not None and v_el.text is not None:
                        raw_v = v_el.text
                        if c_type == 's' and raw_v.isdigit() and int(raw_v) < len(shared_strings):
                            val = shared_strings[int(raw_v)]
                        else:
                            val = raw_v
                cells[idx] = val
            if max_idx >= 0:
                writer.writerow([cells.get(i, '') for i in range(max_idx + 1)])
                row_count += 1
                if row_count > MAX_CSV_ROWS + 5:
                    break
        return buf.getvalue()


def decode_uploaded_csv(uploaded_file):
    """Validate uploaded CSV or Excel (.xlsx) file extension, size, and encoding, returning CSV text."""
    filename = (getattr(uploaded_file, 'name', '') or '').strip()
    lower_name = filename.lower()
    if not (lower_name.endswith('.csv') or lower_name.endswith('.xlsx')):
        raise ValidationError('Invalid file type. Please upload a .csv or .xlsx Excel file.')

    size = getattr(uploaded_file, 'size', None)
    if size is not None:
        if size == 0:
            raise ValidationError('The uploaded file is empty.')
        if size > MAX_CSV_FILE_SIZE_BYTES:
            raise ValidationError('The uploaded file exceeds the 2 MB maximum size limit.')

    raw_bytes = uploaded_file.read()
    if not raw_bytes:
        raise ValidationError('The uploaded file is empty.')
    if len(raw_bytes) > MAX_CSV_FILE_SIZE_BYTES:
        raise ValidationError('The uploaded file exceeds the 2 MB maximum size limit.')

    if lower_name.endswith('.xlsx'):
        return _xlsx_bytes_to_csv_text(raw_bytes)

    if b'\x00' in raw_bytes:
        raise ValidationError('Invalid CSV content detected (binary file is not allowed).')

    for encoding in ('utf-8-sig', 'utf-8', 'cp1252'):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue

    raise ValidationError('Could not read the CSV file. Please save it as CSV UTF-8 and try again.')


def _parse_degree_level(raw_value):
    text = (raw_value or '').strip().lower()
    if text in {'bachelors', "bachelor's", 'bachelor', 'ug', 'undergraduate'}:
        return Course.DEGREE_BACHELORS
    if text in {'masters', "master's", 'master', 'pg', 'postgraduate'}:
        return Course.DEGREE_MASTERS
    return None


def _parse_optional_decimal(raw_value, label, errors, allow_commas=False):
    text = (raw_value or '').strip()
    if not text:
        return None
    if text.lower() in UNKNOWN_PLACEHOLDER_TOKENS:
        errors.append(f"{label}: leave cell blank if unknown (do not write '{text}').")
        return None
    cleaned = text.replace(',', '') if allow_commas else text
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        errors.append(f"{label}: '{text}' is not a valid number.")
        return None


def _parse_optional_date(raw_value, label, errors):
    text = (raw_value or '').strip()
    if not text:
        return None
    if text.lower() in UNKNOWN_PLACEHOLDER_TOKENS:
        errors.append(f"{label}: leave cell blank if unknown (do not write '{text}').")
        return None
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%Y/%m/%d'):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    errors.append(f"{label}: '{text}' must be YYYY-MM-DD (e.g. 2026-12-01).")
    return None


def _parse_optional_bool(raw_value, default, label, errors):
    text = (raw_value or '').strip().lower()
    if not text:
        return default
    if text in {'true', '1', 'yes', 'y'}:
        return True
    if text in {'false', '0', 'no', 'n'}:
        return False
    errors.append(f"{label}: use TRUE/FALSE or leave blank.")
    return default


def _normalize_headers(raw_headers):
    mapped = []
    unknown_headers = []
    seen_targets = set()

    for idx, header in enumerate(raw_headers):
        normalized = (header or '').strip().lower().replace('-', '_')
        target = HEADER_ALIASES.get(normalized) or HEADER_ALIASES.get(normalized.replace('_', ' '))
        if target and target not in seen_targets:
            mapped.append((idx, target))
            seen_targets.add(target)
        elif target:
            unknown_headers.append(f'{header} (duplicate column)')
        elif (header or '').strip():
            unknown_headers.append(header.strip())

    return mapped, seen_targets, unknown_headers


def _format_value_for_diff(val):
    if val is None or val == '':
        return '(blank)'
    if isinstance(val, date):
        return val.isoformat()
    return str(val)


def validate_csv_import(
    csv_text,
    university,
    import_mode='create_only',
    requirement_template=None,
):
    """
    Parse and validate an entire CSV text for a single University without saving anything.
    Returns a structured preview dict containing global_errors, file_warnings, rows, and summary.
    """
    result = {
        'global_errors': [],
        'file_warnings': [],
        'rows': [],
        'summary': {
            'total_rows': 0,
            'create_count': 0,
            'update_count': 0,
            'error_count': 0,
            'warning_count': 0,
        },
        'can_import': False,
    }

    reader = csv.reader(io.StringIO(csv_text))
    try:
        raw_headers = next(reader)
    except StopIteration:
        result['global_errors'].append('The CSV file has no header row.')
        return result

    mapped_headers, seen_targets, unknown_headers = _normalize_headers(raw_headers)
    missing_required = [col for col in ('course_name', 'degree_level') if col not in seen_targets]
    if missing_required:
        result['global_errors'].append(
            f"Missing required column(s): {', '.join(missing_required)}. "
            'Download the CSV template to see the exact column names.'
        )
        return result

    if unknown_headers:
        result['file_warnings'].append(
            f"Unrecognized column(s) will be ignored: {', '.join(unknown_headers)}."
        )

    existing_courses = list(Course.objects.filter(university=university))
    existing_by_code = {}
    existing_no_code_by_name = {}
    existing_all_by_name = {}

    for existing in existing_courses:
        if existing.program_code:
            existing_by_code[(existing.degree_level, existing.program_code.lower())] = existing
        else:
            existing_no_code_by_name[(existing.degree_level, existing.name.lower())] = existing
        existing_all_by_name.setdefault((existing.degree_level, existing.name.lower()), []).append(existing)

    seen_in_csv = {}
    row_number = 1  # Header is row 1; first data row is row 2

    for raw_row in reader:
        row_number += 1
        if not any((cell or '').strip() for cell in raw_row):
            continue

        result['summary']['total_rows'] += 1
        if result['summary']['total_rows'] > MAX_CSV_ROWS:
            result['global_errors'].append(
                f'CSV exceeds the maximum limit of {MAX_CSV_ROWS} courses per upload.'
            )
            break

        raw_dict = {}
        for idx, target in mapped_headers:
            raw_dict[target] = (raw_row[idx] if idx < len(raw_row) else '').strip()

        row_errors = []
        row_warnings = []

        course_name = raw_dict.get('course_name', '')
        program_code = raw_dict.get('program_code', '')
        degree_level_raw = raw_dict.get('degree_level', '')
        degree_level = _parse_degree_level(degree_level_raw)

        if not course_name:
            row_errors.append('Course name is required.')
        else:
            from .course_title_rules import non_program_reason, without_icons
            course_name = without_icons(course_name)
            official_source_preview = raw_dict.get('official_source_url', '')
            if raw_dict.get('is_active', '').strip().lower() not in ('0', 'false', 'no'):
                invalid_title_reason = non_program_reason(course_name, official_source_preview)
                if invalid_title_reason:
                    row_errors.append(
                        f"Course title rejected ({invalid_title_reason}): '{course_name}'."
                    )
        if not degree_level:
            row_errors.append(
                f"Invalid degree_level '{degree_level_raw}'. Use Bachelor's or Master's."
            )

        tuition_fee = _parse_optional_decimal(
            raw_dict.get('tuition_fee', ''), 'tuition_fee', row_errors, allow_commas=True
        )
        currency = raw_dict.get('currency', '').upper()
        tuition_academic_year = raw_dict.get('tuition_academic_year', '')
        tuition_fee_period = raw_dict.get('tuition_fee_period', '')
        duration = raw_dict.get('duration', '')
        intake = raw_dict.get('intake', '')

        min_ielts_overall = _parse_optional_decimal(
            raw_dict.get('min_ielts_overall', ''), 'min_ielts_overall', row_errors
        )
        min_ielts_listening = _parse_optional_decimal(
            raw_dict.get('min_ielts_listening', ''), 'min_ielts_listening', row_errors
        )
        min_ielts_reading = _parse_optional_decimal(
            raw_dict.get('min_ielts_reading', ''), 'min_ielts_reading', row_errors
        )
        min_ielts_writing = _parse_optional_decimal(
            raw_dict.get('min_ielts_writing', ''), 'min_ielts_writing', row_errors
        )
        min_ielts_speaking = _parse_optional_decimal(
            raw_dict.get('min_ielts_speaking', ''), 'min_ielts_speaking', row_errors
        )
        min_gpa_cgpa = _parse_optional_decimal(
            raw_dict.get('min_gpa_cgpa', ''), 'min_gpa_cgpa', row_errors
        )
        grading_scale = raw_dict.get('grading_scale', '')
        academic_background_requirements = raw_dict.get('academic_background_requirements', '')
        scholarship_details = raw_dict.get('scholarship_details', '')
        official_source_url = raw_dict.get('official_source_url', '')
        verification_date = _parse_optional_date(
            raw_dict.get('verification_date', ''), 'verification_date', row_errors
        )
        is_demo = _parse_optional_bool(raw_dict.get('is_demo', ''), False, 'is_demo', row_errors)
        is_active = _parse_optional_bool(raw_dict.get('is_active', ''), True, 'is_active', row_errors)

        # Apply optional RequirementTemplate ONLY to blank fields and only if degree_level matches
        applied_template_id = None
        if requirement_template is not None:
            if degree_level and requirement_template.degree_level != degree_level:
                row_errors.append(
                    f"Requirement template '{requirement_template.name}' is for "
                    f"{requirement_template.get_degree_level_display()}, but this row is "
                    f"{dict(Course.DEGREE_LEVEL_CHOICES).get(degree_level, degree_level)}."
                )
            else:
                applied_template_id = requirement_template.pk
                if min_ielts_overall is None:
                    min_ielts_overall = requirement_template.min_ielts_overall
                if min_ielts_listening is None:
                    min_ielts_listening = requirement_template.min_ielts_listening
                if min_ielts_reading is None:
                    min_ielts_reading = requirement_template.min_ielts_reading
                if min_ielts_writing is None:
                    min_ielts_writing = requirement_template.min_ielts_writing
                if min_ielts_speaking is None:
                    min_ielts_speaking = requirement_template.min_ielts_speaking
                if min_gpa_cgpa is None:
                    min_gpa_cgpa = requirement_template.min_gpa_cgpa
                if not grading_scale:
                    grading_scale = requirement_template.grading_scale
                if not academic_background_requirements:
                    academic_background_requirements = requirement_template.academic_background_requirements
                if not official_source_url:
                    official_source_url = requirement_template.official_source_url
                if verification_date is None:
                    verification_date = requirement_template.verification_date

        # Helpful non-blocking warnings for incomplete pairs
        if tuition_fee is not None and not currency:
            row_warnings.append('Tuition fee provided without currency code.')
        if min_gpa_cgpa is not None and not grading_scale:
            row_warnings.append('Minimum GPA/CGPA provided without grading scale.')

        # Intra-CSV duplicate check
        if degree_level and course_name:
            if program_code:
                csv_key = (degree_level, 'code', program_code.lower())
            else:
                csv_key = (degree_level, 'name', course_name.lower())

            if csv_key in seen_in_csv:
                first_row = seen_in_csv[csv_key]
                row_errors.append(f'Duplicate course inside CSV (matches row {first_row}).')
            else:
                seen_in_csv[csv_key] = row_number

        # Match existing database record strictly (never merge distinct program codes or similar names)
        matched_course = None
        if degree_level and course_name:
            if program_code:
                matched_course = existing_by_code.get((degree_level, program_code.lower()))
                if matched_course is None and (degree_level, course_name.lower()) in existing_all_by_name:
                    row_warnings.append(
                        'A course with this exact name exists with a different or blank program code; '
                        'it will be kept separate.'
                    )
            else:
                matched_course = existing_no_code_by_name.get((degree_level, course_name.lower()))
                if matched_course is None and (degree_level, course_name.lower()) in existing_all_by_name:
                    row_warnings.append(
                        'A coded course with this name already exists; provide its program_code to update it, '
                        'or keep a distinct program code.'
                    )

        action = 'create'
        changes = []

        if matched_course is not None:
            if import_mode != 'update_existing':
                row_errors.append(
                    f"Duplicate course already exists in database (ID #{matched_course.pk}). "
                    "Switch to 'Explicit Update Mode' to update existing courses."
                )
            else:
                action = 'update'
                candidate_fields = {
                    'name': course_name,
                    'program_code': program_code,
                    'tuition_fee': tuition_fee,
                    'currency': currency,
                    'tuition_academic_year': tuition_academic_year,
                    'tuition_fee_period': tuition_fee_period,
                    'duration': duration,
                    'intake': intake,
                    'min_ielts_overall': min_ielts_overall,
                    'min_ielts_listening': min_ielts_listening,
                    'min_ielts_reading': min_ielts_reading,
                    'min_ielts_writing': min_ielts_writing,
                    'min_ielts_speaking': min_ielts_speaking,
                    'min_gpa_cgpa': min_gpa_cgpa,
                    'grading_scale': grading_scale,
                    'academic_background_requirements': academic_background_requirements,
                    'scholarship_details': scholarship_details,
                    'official_source_url': official_source_url,
                    'verification_date': verification_date,
                }
                # Only update non-blank unlocked fields; preserve blank & LOCKED fields
                sync_settings = SyncSettings.get_solo()
                locked_skipped = []
                for field_name, new_val in candidate_fields.items():
                    if new_val is None or new_val == '':
                        continue
                    old_val = getattr(matched_course, field_name)
                    if old_val != new_val:
                        if field_name != 'verification_date':
                            policy, _ = resolve_field_policy(matched_course, field_name, sync_settings=sync_settings)
                            if policy == POLICY_LOCKED:
                                locked_skipped.append(field_name)
                                continue
                        changes.append(
                            f'{field_name}: {_format_value_for_diff(old_val)} -> {_format_value_for_diff(new_val)}'
                        )

                if locked_skipped:
                    row_warnings.append(
                        f"Skipped LOCKED field(s) (preserved existing values): {', '.join(locked_skipped)}."
                    )

                if raw_dict.get('is_demo', ''):
                    if matched_course.is_demo != is_demo:
                        changes.append(f'is_demo: {matched_course.is_demo} -> {is_demo}')
                if raw_dict.get('is_active', ''):
                    if matched_course.is_active != is_active:
                        changes.append(f'is_active: {matched_course.is_active} -> {is_active}')

                if matched_course.verification_date and changes and not raw_dict.get('verification_date', ''):
                    row_warnings.append(
                        f'Course was previously verified on {matched_course.verification_date}; '
                        'existing verified fields will be updated.'
                    )
                elif changes:
                    row_warnings.append(f"Updates existing course (ID #{matched_course.pk}).")
                else:
                    row_warnings.append(
                        f"Matches existing course (ID #{matched_course.pk}) with no field changes."
                    )

        # Model-level field validation (e.g. URL format, IELTS 0.5 step, decimal ranges)
        if not row_errors:
            if matched_course is not None and action == 'update':
                probe = Course(
                    pk=matched_course.pk,
                    university=university,
                    name=course_name or matched_course.name,
                    program_code=program_code or matched_course.program_code,
                    degree_level=degree_level,
                    tuition_fee=tuition_fee if tuition_fee is not None else matched_course.tuition_fee,
                    currency=currency or matched_course.currency,
                    tuition_academic_year=tuition_academic_year or matched_course.tuition_academic_year,
                    tuition_fee_period=tuition_fee_period or matched_course.tuition_fee_period,
                    duration=duration or matched_course.duration,
                    intake=intake or matched_course.intake,
                    min_ielts_overall=(
                        min_ielts_overall
                        if min_ielts_overall is not None
                        else matched_course.min_ielts_overall
                    ),
                    min_ielts_listening=(
                        min_ielts_listening
                        if min_ielts_listening is not None
                        else matched_course.min_ielts_listening
                    ),
                    min_ielts_reading=(
                        min_ielts_reading
                        if min_ielts_reading is not None
                        else matched_course.min_ielts_reading
                    ),
                    min_ielts_writing=(
                        min_ielts_writing
                        if min_ielts_writing is not None
                        else matched_course.min_ielts_writing
                    ),
                    min_ielts_speaking=(
                        min_ielts_speaking
                        if min_ielts_speaking is not None
                        else matched_course.min_ielts_speaking
                    ),
                    min_gpa_cgpa=(
                        min_gpa_cgpa if min_gpa_cgpa is not None else matched_course.min_gpa_cgpa
                    ),
                    grading_scale=grading_scale or matched_course.grading_scale,
                    academic_background_requirements=(
                        academic_background_requirements or matched_course.academic_background_requirements
                    ),
                    scholarship_details=scholarship_details or matched_course.scholarship_details,
                    official_source_url=official_source_url or matched_course.official_source_url,
                    verification_date=verification_date or matched_course.verification_date,
                    requirement_template_id=applied_template_id or matched_course.requirement_template_id,
                    is_demo=is_demo if raw_dict.get('is_demo', '') else matched_course.is_demo,
                    is_active=is_active if raw_dict.get('is_active', '') else matched_course.is_active,
                )
                probe._state.adding = False
            else:
                probe = Course(
                    university=university,
                    name=course_name,
                    program_code=program_code,
                    degree_level=degree_level,
                    tuition_fee=tuition_fee,
                    currency=currency,
                    tuition_academic_year=tuition_academic_year,
                    tuition_fee_period=tuition_fee_period,
                    duration=duration,
                    intake=intake,
                    min_ielts_overall=min_ielts_overall,
                    min_ielts_listening=min_ielts_listening,
                    min_ielts_reading=min_ielts_reading,
                    min_ielts_writing=min_ielts_writing,
                    min_ielts_speaking=min_ielts_speaking,
                    min_gpa_cgpa=min_gpa_cgpa,
                    grading_scale=grading_scale,
                    academic_background_requirements=academic_background_requirements,
                    scholarship_details=scholarship_details,
                    official_source_url=official_source_url,
                    verification_date=verification_date,
                    requirement_template_id=applied_template_id,
                    is_demo=is_demo,
                    is_active=is_active,
                )

            try:
                probe.full_clean()
            except ValidationError as exc:
                for field_name, field_errors in exc.message_dict.items():
                    for msg in field_errors:
                        row_errors.append(f'{field_name}: {msg}')

        if row_errors:
            result['summary']['error_count'] += 1
        elif action == 'update':
            result['summary']['update_count'] += 1
        else:
            result['summary']['create_count'] += 1

        if row_warnings:
            result['summary']['warning_count'] += len(row_warnings)

        result['rows'].append({
            'row_number': row_number,
            'action': 'error' if row_errors else action,
            'matched_course_id': matched_course.pk if matched_course else None,
            'course_name': course_name,
            'program_code': program_code,
            'degree_level': degree_level or degree_level_raw,
            'degree_label': dict(Course.DEGREE_LEVEL_CHOICES).get(degree_level, degree_level_raw),
            'tuition_display': (
                f"{currency + ' ' if currency else ''}{tuition_fee}"
                if tuition_fee is not None
                else '(blank / unknown)'
            ),
            'ielts_display': str(min_ielts_overall) if min_ielts_overall is not None else '(blank / unknown)',
            'gpa_display': (
                f"{min_gpa_cgpa}{(' (' + grading_scale + ')') if grading_scale else ''}"
                if min_gpa_cgpa is not None
                else '(blank / unknown)'
            ),
            'intake': intake or '(blank)',
            'duration': duration or '(blank)',
            'changes': changes,
            'errors': row_errors,
            'warnings': row_warnings,
            'data': {
                'name': course_name,
                'program_code': program_code,
                'degree_level': degree_level,
                'tuition_fee': tuition_fee,
                'currency': currency,
                'tuition_academic_year': tuition_academic_year,
                'tuition_fee_period': tuition_fee_period,
                'duration': duration,
                'intake': intake,
                'min_ielts_overall': min_ielts_overall,
                'min_ielts_listening': min_ielts_listening,
                'min_ielts_reading': min_ielts_reading,
                'min_ielts_writing': min_ielts_writing,
                'min_ielts_speaking': min_ielts_speaking,
                'min_gpa_cgpa': min_gpa_cgpa,
                'grading_scale': grading_scale,
                'academic_background_requirements': academic_background_requirements,
                'scholarship_details': scholarship_details,
                'official_source_url': official_source_url,
                'verification_date': verification_date,
                'requirement_template_id': applied_template_id,
                'is_demo': is_demo,
                'is_active': is_active,
                'has_explicit_is_demo': bool(raw_dict.get('is_demo', '')),
                'has_explicit_is_active': bool(raw_dict.get('is_active', '')),
            },
        })

    if result['summary']['total_rows'] == 0 and not result['global_errors']:
        result['global_errors'].append('The CSV file contains headers only and zero course rows.')

    result['can_import'] = (
        not result['global_errors']
        and result['summary']['total_rows'] > 0
        and result['summary']['error_count'] == 0
    )
    return result


def execute_csv_import(
    csv_text,
    university,
    import_mode='create_only',
    requirement_template=None,
    actor=None,
):
    """
    Re-validate the full CSV and atomically create/update all Course records.
    Either all validated records are saved or none are saved.
    """
    preview = validate_csv_import(
        csv_text=csv_text,
        university=university,
        import_mode=import_mode,
        requirement_template=requirement_template,
    )
    if not preview['can_import']:
        raise ValidationError('CSV validation failed. No courses were imported.')

    created_count = 0
    updated_count = 0

    with transaction.atomic():
        for row in preview['rows']:
            payload = row['data']
            if row['action'] == 'update' and row['matched_course_id']:
                course = Course.objects.select_for_update().get(
                    pk=row['matched_course_id'],
                    university=university,
                )
                old_snapshot = {
                    f: getattr(course, f)
                    for f in (
                        'name', 'program_code', 'currency', 'tuition_academic_year',
                        'tuition_fee_period', 'duration', 'intake', 'grading_scale',
                        'academic_background_requirements', 'scholarship_details',
                        'official_source_url', 'tuition_fee', 'min_ielts_overall',
                        'min_ielts_listening', 'min_ielts_reading', 'min_ielts_writing',
                        'min_ielts_speaking', 'min_gpa_cgpa',
                    )
                }
                sync_settings = SyncSettings.get_solo()
                for field_name in (
                    'name',
                    'program_code',
                    'currency',
                    'tuition_academic_year',
                    'tuition_fee_period',
                    'duration',
                    'intake',
                    'grading_scale',
                    'academic_background_requirements',
                    'scholarship_details',
                    'official_source_url',
                ):
                    if payload[field_name] != '':
                        if resolve_field_policy(course, field_name, sync_settings=sync_settings)[0] == POLICY_LOCKED:
                            continue
                        setattr(course, field_name, payload[field_name])

                for nullable_field in (
                    'tuition_fee',
                    'min_ielts_overall',
                    'min_ielts_listening',
                    'min_ielts_reading',
                    'min_ielts_writing',
                    'min_ielts_speaking',
                    'min_gpa_cgpa',
                    'verification_date',
                ):
                    if payload[nullable_field] is not None:
                        if (
                            nullable_field != 'verification_date'
                            and resolve_field_policy(course, nullable_field, sync_settings=sync_settings)[0] == POLICY_LOCKED
                        ):
                            continue
                        setattr(course, nullable_field, payload[nullable_field])

                if payload['requirement_template_id']:
                    course.requirement_template_id = payload['requirement_template_id']
                if payload['has_explicit_is_demo']:
                    course.is_demo = payload['is_demo']
                if payload['has_explicit_is_active']:
                    course.is_active = payload['is_active']

                course.full_clean()
                course.save()
                for field_name, old_val in old_snapshot.items():
                    new_val = getattr(course, field_name)
                    if old_val != new_val:
                        CourseChangeHistory.objects.create(
                            university=university,
                            course=course,
                            field_name=field_name,
                            old_value='' if old_val is None else str(old_val),
                            new_value='' if new_val is None else str(new_val),
                            change_source=CourseChangeHistory.SOURCE_CSV_IMPORT,
                            source_url=course.official_source_url,
                            reason='Bulk CSV Explicit Update Mode',
                            changed_by=actor,
                        )
                updated_count += 1
            else:
                course = Course(
                    university=university,
                    name=payload['name'],
                    program_code=payload['program_code'],
                    degree_level=payload['degree_level'],
                    tuition_fee=payload['tuition_fee'],
                    currency=payload['currency'],
                    tuition_academic_year=payload['tuition_academic_year'],
                    tuition_fee_period=payload['tuition_fee_period'],
                    duration=payload['duration'],
                    intake=payload['intake'],
                    min_ielts_overall=payload['min_ielts_overall'],
                    min_ielts_listening=payload['min_ielts_listening'],
                    min_ielts_reading=payload['min_ielts_reading'],
                    min_ielts_writing=payload['min_ielts_writing'],
                    min_ielts_speaking=payload['min_ielts_speaking'],
                    min_gpa_cgpa=payload['min_gpa_cgpa'],
                    grading_scale=payload['grading_scale'],
                    academic_background_requirements=payload['academic_background_requirements'],
                    scholarship_details=payload['scholarship_details'],
                    official_source_url=payload['official_source_url'],
                    verification_date=payload['verification_date'],
                    requirement_template_id=payload['requirement_template_id'],
                    is_demo=payload['is_demo'],
                    is_active=payload['is_active'],
                )
                course.full_clean()
                course.save()
                created_count += 1

    return {
        'created_count': created_count,
        'updated_count': updated_count,
    }
