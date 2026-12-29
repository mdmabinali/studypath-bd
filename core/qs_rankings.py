import json
import re
import time
from urllib.parse import urljoin, urlparse

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .course_discovery import (
    DEFAULT_USER_AGENT,
    _build_robot_parser,
    _is_blocked_or_captcha,
    default_http_fetcher,
    fetch_with_retry,
    validate_public_https_url,
)
from .models import University, UniversityRanking

OFFICIAL_QS_RANKINGS_URL = 'https://www.topuniversities.com/world-university-rankings'
DEFAULT_QS_EDITION = 2027


def import_verified_qs_records(records, edition_year=DEFAULT_QS_EDITION, source_url=OFFICIAL_QS_RANKINGS_URL):
    """
    Safely import or verify QS World University Rankings records (single rank, tied '=19',
    range band '151-160', or explicit NOT_RANKED_IN_VERIFIED_EDITION) without fabricating ranks.
    """
    now = timezone.now()
    updated = 0
    unranked_marked = 0
    with transaction.atomic():
        universities = list(
            University.objects.filter(is_active=True).select_related('country').prefetch_related('aliases')
        )
        by_key = {}
        by_domain = {}
        for u in universities:
            by_key[(u.country.name.lower(), u.canonical_key or University.build_canonical_key(u.name))] = u
            if u.official_domain:
                by_domain[u.official_domain.lower()] = u

        for row in records:
            raw_name = (row.get('name') or '').strip()
            raw_country = (row.get('country') or '').strip().lower()
            raw_domain = (row.get('official_domain') or '').strip().lower().removeprefix('www.')
            uni = by_domain.get(raw_domain) if raw_domain else None
            if uni is None and raw_name and raw_country:
                uni = by_key.get((raw_country, University.build_canonical_key(raw_name)))
            if uni is None:
                continue

            raw_status = row.get('ranking_status') or ''
            raw_rank = row.get('rank_display') or row.get('qs_ranking') or ''
            uni_source = (row.get('qs_source_url') or source_url)[:500]
            if raw_status == University.RANKING_NOT_RANKED or str(raw_rank).strip().lower() in ('unranked', 'not ranked'):
                uni.qs_ranking = None
                uni.qs_rank_display = ''
                uni.qs_ranking_year = edition_year
                uni.qs_source_url = uni_source
                uni.ranking_status = University.RANKING_NOT_RANKED
                uni.qs_last_checked_at = now
                uni.save(update_fields=['qs_ranking', 'qs_rank_display', 'qs_ranking_year', 'qs_source_url', 'ranking_status', 'qs_last_checked_at'])
                unranked_marked += 1
                continue

            world_rank, low_b, high_b, display_val = _parse_rank_display(raw_rank)
            if not world_rank:
                continue
            uni.qs_ranking = world_rank
            uni.qs_rank_display = display_val[:40]
            uni.qs_ranking_year = edition_year
            uni.qs_source_url = uni_source
            uni.ranking_status = University.RANKING_RANKED
            uni.qs_last_checked_at = now
            uni.save(update_fields=['qs_ranking', 'qs_rank_display', 'qs_ranking_year', 'qs_source_url', 'ranking_status', 'qs_last_checked_at'])
            UniversityRanking.objects.update_or_create(
                university=uni,
                ranking_provider='QS World University Rankings',
                ranking_edition=str(edition_year),
                defaults={
                    'world_rank': world_rank,
                    'rank_lower_bound': low_b,
                    'rank_upper_bound': high_b,
                    'rank_display_value': display_val[:40],
                    'official_ranking_url': uni_source,
                    'last_checked_at': now,
                    'last_verified_at': now,
                    'ranking_status': University.RANKING_RANKED,
                },
            )
            updated += 1
    cache.delete('studypath_public_catalog_v1')
    return {'updated': updated, 'unranked_marked': unranked_marked, 'edition': edition_year}


def _parse_rank_display(raw_rank):
    """Parse QS rank string ('25', '=150', '301-350', '1201-1400') without fabricating exact ranks."""
    text = str(raw_rank or '').strip()
    if not text:
        return None, None, None, ''
    display = text
    range_match = re.match(r'^[#=]?\s*(\d+)\s*[-–]\s*(\d+)$', text)
    if range_match:
        low = int(range_match.group(1))
        high = int(range_match.group(2))
        return low, low, high, display
    single_match = re.match(r'^[#=]?\s*(\d+)\+?$', text)
    if single_match:
        val = int(single_match.group(1))
        return val, val, val, f'#{val}' if text.isdigit() else display
    return None, None, None, display


def _extract_qs_entries(res, fetcher=None, max_api_pages=8, crawl_delay=0.0):
    """
    Extract official QS ranking entries from permitted JSON or the public TopUniversities
    rankings endpoint referenced in the official QS rankings page.
    """
    body = (res.body or '').strip()
    if not body:
        return [], None, ''

    if (res.content_type or '').lower().startswith('application/json') or body.startswith('{') or body.startswith('['):
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            return [], None, ''
        if isinstance(payload, dict):
            edition = payload.get('edition') or payload.get('year') or payload.get('ranking_year')
            entries = (
                payload.get('rankings')
                or payload.get('universities')
                or payload.get('data')
                or payload.get('score_nodes')
                or []
            )
            return entries if isinstance(entries, list) else [], edition, ''
        if isinstance(payload, list):
            return payload, None, ''

    # Detect live TopUniversities WUR nid & edition from official rankings HTML
    nid_match = re.search(r'"nid"\s*:\s*"?(\d{6,8})"?', body) or re.search(r'nid=(\d{6,8})', body)
    title_match = re.search(r'QS World University Rankings\s*(20\d{2})', body, re.I)
    if nid_match and fetcher is not None:
        nid = nid_match.group(1)
        edition = title_match.group(1) if title_match else ''
        all_nodes = []
        total_pages = 1
        page_idx = 0
        while page_idx < min(total_pages, max_api_pages):
            if page_idx > 0 and crawl_delay > 0:
                time.sleep(crawl_delay)
            ep_url = (
                f'https://www.topuniversities.com/rankings/endpoint'
                f'?nid={nid}&page={page_idx}&items_per_page=200&tab=indicators'
            )
            ep_res = fetch_with_retry(fetcher, ep_url, max_retries=1)
            if ep_res.status != 200 or not ep_res.body:
                break
            try:
                ep_json = json.loads(ep_res.body)
            except json.JSONDecodeError:
                break
            nodes = ep_json.get('score_nodes') or []
            if not nodes:
                break
            all_nodes.extend(nodes)
            total_pages = int(ep_json.get('total_pages') or 1)
            page_idx += 1
        return all_nodes, edition, f'nid={nid} ({len(all_nodes)} rows)'

    return [], None, ''


def sync_qs_rankings(fetcher=None, source_url=OFFICIAL_QS_RANKINGS_URL, live_crawl_delay=1.5):
    """
    Check the official QS World University Rankings source politely.
    Preserves existing verified rankings if QS restricts automated access or has no new edition,
    records UniversityRanking historical editions, and clears catalog caches when updated.
    """
    is_default_fetcher = fetcher is None
    if fetcher is None:
        fetcher = default_http_fetcher

    try:
        validated_url = validate_public_https_url(source_url, resolve_dns=False)
    except ValidationError as exc:
        return {
            'status': 'failed',
            'updated_count': 0,
            'checked_at': timezone.now().isoformat(),
            'source_url': source_url,
            'message': f'Invalid QS source URL: {exc.messages[0]}',
        }

    robot_parser = _build_robot_parser(validated_url, fetcher)
    if robot_parser and not robot_parser.can_fetch(DEFAULT_USER_AGENT, validated_url):
        return {
            'status': 'blocked',
            'updated_count': 0,
            'checked_at': timezone.now().isoformat(),
            'source_url': validated_url,
            'message': 'Official QS source disallows automated crawling in robots.txt; existing rankings preserved.',
        }

    res = fetch_with_retry(fetcher, validated_url, max_retries=1)
    blocked = _is_blocked_or_captcha(res)
    if blocked:
        return {
            'status': 'blocked',
            'updated_count': 0,
            'checked_at': timezone.now().isoformat(),
            'source_url': validated_url,
            'message': f'Official QS source restricted automated access ({blocked}); existing rankings preserved.',
        }

    if res.status != 200 or not res.body:
        return {
            'status': 'failed',
            'updated_count': 0,
            'checked_at': timezone.now().isoformat(),
            'source_url': validated_url,
            'message': f'Could not read QS source (HTTP {res.status}); existing rankings preserved.',
        }

    delay = live_crawl_delay if is_default_fetcher else 0.0
    entries, default_edition, meta_note = _extract_qs_entries(res, fetcher=fetcher, crawl_delay=delay)
    now = timezone.now()
    if not entries:
        return {
            'status': 'needs_credentials_or_feed',
            'updated_count': 0,
            'checked_at': now.isoformat(),
            'source_url': validated_url,
            'message': (
                'No structured QS ranking feed detected on public HTML response; '
                'permitted QS data API/licensing or manual Admin entry is required. Existing rankings preserved.'
            ),
        }

    updated = 0
    matched_ids = set()
    edition_label = str(default_edition or now.year)
    with transaction.atomic():
        universities = list(
            University.objects.filter(is_active=True)
            .select_related('country')
            .prefetch_related('aliases')
        )
        by_country_key = {}
        by_domain = {}
        by_name = {}
        for u in universities:
            c_low = u.country.name.lower()
            ckey = u.canonical_key or University.build_canonical_key(u.name)
            by_country_key[(c_low, ckey)] = u
            by_name[(c_low, u.name.lower())] = u
            for alias in u.aliases.all():
                by_country_key[(c_low, alias.normalized_alias)] = u
            if u.official_domain:
                by_domain[u.official_domain.lower()] = u

        country_alias_map = {
            'uk': 'united kingdom',
            'united kingdom': 'united kingdom',
            'australia': 'australia',
            'canada': 'canada',
            'new zealand': 'new zealand',
            'malaysia': 'malaysia',
            'south korea': 'south korea',
            'republic of korea': 'south korea',
        }

        for row in entries:
            if not isinstance(row, dict):
                continue
            raw_title = re.sub(r'<[^>]+>', '', str(row.get('title') or row.get('name') or row.get('university') or '')).strip()
            raw_country = country_alias_map.get(str(row.get('country') or '').strip().lower(), str(row.get('country') or '').strip().lower())
            website = str(row.get('official_website') or row.get('url') or '').strip()
            domain = (urlparse(website).hostname or '').lower().removeprefix('www.') if website else ''

            uni = by_domain.get(domain) if domain else None
            if not uni and raw_title:
                t_key = University.build_canonical_key(raw_title)
                if raw_country:
                    uni = by_country_key.get((raw_country, t_key)) or by_name.get((raw_country, raw_title.lower()))
                else:
                    uni = next((u for (c, k), u in by_country_key.items() if k == t_key), None)
                    if not uni:
                        uni = next((u for (c, n), u in by_name.items() if n == raw_title.lower()), None)
            if not uni:
                continue

            raw_rank = row.get('rank_display') or row.get('qs_ranking') or row.get('rank')
            raw_year = row.get('qs_ranking_year') or row.get('edition') or default_edition
            world_rank, low_b, high_b, display_val = _parse_rank_display(raw_rank)
            try:
                year_val = int(re.sub(r'[^0-9]', '', str(raw_year))) if raw_year not in (None, '') else None
            except (TypeError, ValueError):
                year_val = None

            raw_path = str(row.get('qs_source_url') or row.get('path') or '').strip()
            uni_source = urljoin(validated_url, raw_path)[:500] if raw_path else validated_url

            changed = []
            if world_rank and world_rank > 0 and uni.qs_ranking != world_rank:
                uni.qs_ranking = world_rank
                changed.append('qs_ranking')
            if display_val and uni.qs_rank_display != display_val:
                uni.qs_rank_display = display_val[:40]
                changed.append('qs_rank_display')
            if year_val and 2000 <= year_val <= 2035 and uni.qs_ranking_year != year_val:
                uni.qs_ranking_year = year_val
                changed.append('qs_ranking_year')
            if uni_source and uni.qs_source_url != uni_source:
                uni.qs_source_url = uni_source
                changed.append('qs_source_url')
            if uni.ranking_status != University.RANKING_RANKED:
                uni.ranking_status = University.RANKING_RANKED
                changed.append('ranking_status')
            uni.qs_last_checked_at = now
            changed.append('qs_last_checked_at')
            uni.save(update_fields=list(dict.fromkeys(changed)))

            UniversityRanking.objects.update_or_create(
                university=uni,
                ranking_provider='QS World University Rankings',
                ranking_edition=str(year_val or edition_label)[:32],
                defaults={
                    'world_rank': world_rank,
                    'rank_lower_bound': low_b,
                    'rank_upper_bound': high_b,
                    'rank_display_value': display_val[:40],
                    'official_ranking_url': uni_source[:500],
                    'last_checked_at': now,
                    'last_verified_at': now,
                    'ranking_status': University.RANKING_RANKED,
                },
            )
            matched_ids.add(uni.pk)
            if 'qs_ranking' in changed or 'qs_ranking_year' in changed or 'qs_rank_display' in changed:
                updated += 1

    cache.delete('studypath_public_catalog_v1')
    return {
        'status': 'success',
        'updated_count': updated,
        'matched_count': len(matched_ids),
        'checked_at': now.isoformat(),
        'source_url': validated_url,
        'message': f'Checked QS rankings ({meta_note or edition_label}). Matched {len(matched_ids)} university record(s), updated {updated}.',
    }
