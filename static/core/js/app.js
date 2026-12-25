const catalogElement = document.getElementById('study-catalog-data');
let catalogPayload = catalogElement
  ? JSON.parse(catalogElement.textContent)
  : { countries: [], universities: [] };

const subjectSuggestionsElement = document.getElementById('study-subject-suggestions');
const INITIAL_SUBJECT_SUGGESTIONS = subjectSuggestionsElement
  ? JSON.parse(subjectSuggestionsElement.textContent)
  : [];

let countries = catalogPayload.countries || [];
let universityData = catalogPayload.universities || [];

const DEFAULT_NO_ENGLISH_NOTICE =
  'Recommendations are based on your academic profile. English language proficiency may still be required.';
const DEFAULT_ADMISSION_DISCLAIMER = 'Final admission decisions are made by the respective university.';
const INFO_NOT_AVAILABLE = 'Information not available. Please check the official university website.';
const COURSE_INFO_NOT_AVAILABLE = 'Information not available from a verified official source.';

let profile = null;
let currentCountry = null;
let currentUni = null;
let currentCourse = null;
let editingProfile = false;
let uniPage = 1;
const UNI_PAGE_SIZE = 12;
let uniSearchTimer = null;
let uniFetchController = null;
const uniDetailCache = new Map();

const get = id => document.getElementById(id);

const escapeHtml = s => String(s).replace(/[&<>"']/g, c => ({
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;'
}[c]));

function safeHttpUrl(url) {
  const value = String(url || '').trim();
  return /^https?:\/\//i.test(value) ? value : '';
}

function formatDateDMY(isoDate) {
  const raw = String(isoDate || '').trim();
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(raw);
  if (!match) return raw;
  return `${match[3]}/${match[2]}/${match[1]}`;
}

function applyCatalogPayload(payload) {
  if (!payload || typeof payload !== 'object') return;
  uniDetailCache.clear();
  catalogPayload = payload;
  countries = payload.countries || [];
  universityData = payload.universities || [];
  if (currentUni) {
    currentUni = universityData.find(u => u.id === currentUni.id) || currentUni;
  }
}

function programLevel(course) {
  if (course && typeof course === 'object' && course.degree_level) {
    return course.degree_level;
  }
  const title = typeof course === 'string' ? course : (course && course.name) || '';
  if (/^(master(?:'s)?\b|msc\b|ms\b|graduate\b|ma\b|meng\b)/i.test(title)) return 'masters';
  if (/^(bachelor(?:'s)?\b|bsc\b|bs\b|undergraduate\b|ba\b|beng\b)/i.test(title)) return 'bachelors';
  if (/^(phd\b|doctor\b|doctorate\b)/i.test(title)) return 'doctoral';
  return 'other';
}

function studyLevel() {
  return profile && profile.bachelor_cgpa && profile.bachelor_passing_year ? 'masters' : 'bachelors';
}

function levelText() {
  return studyLevel() === 'masters' ? "Master's" : "Bachelor's";
}

function filteredCourses(uni) {
  return (uni.courses || []).filter(c => programLevel(c) === studyLevel());
}

function profileValid() {
  return !!(profile && profile.has_profile && profile.first_name && profile.last_name);
}

function hasEnglishScore() {
  return !!(profile && (profile.ielts_overall || profile.pte_overall));
}

function englishMissingNoticeHtml() {
  if (!profileValid() || hasEnglishScore()) return '';
  const msg = catalogPayload.no_english_notice || DEFAULT_NO_ENGLISH_NOTICE;
  return `<div class="english-notice" role="status"><strong>Note:</strong> ${escapeHtml(msg)}</div>`;
}

function badgeClass(status) {
  if (status === 'eligible') return 'elig-badge elig-eligible';
  if (status === 'not_eligible') return 'elig-badge elig-not_eligible';
  if (status === 'insufficient_information') return 'elig-badge elig-insufficient_information';
  return 'elig-badge elig-potentially_eligible';
}

function uniInitials(name) {
  return String(name || '')
    .replace(/^The\s+/i, '')
    .split(/\s+/)
    .filter(Boolean)
    .map(w => w[0])
    .slice(0, 2)
    .join('')
    .toUpperCase() || 'U';
}

function safeMediaOrHttpUrl(url) {
  const value = String(url || '').trim();
  return /^(?:\/static\/|https?:\/\/)/i.test(value) ? value : '';
}

function uniLogoHtml(uni) {
  const logo = safeMediaOrHttpUrl(uni.logo_url);
  const initials = escapeHtml(uniInitials(uni.name));
  if (!logo) {
    return `<div class="unilogo">${initials}</div>`;
  }
  return `<div class="unilogo"><img src="${escapeHtml(logo)}" alt="${escapeHtml(uni.name)} logo" onerror="this.parentElement.textContent='${initials}'"></div>`;
}

function updateProfileAccess() {
  get('profileAccess').classList.toggle('visible', profileValid());
  get('profileAvatar').textContent = profileValid()
    ? profile.first_name.trim().charAt(0).toUpperCase()
    : '👤';
  get('navAction').textContent = profileValid() ? 'Explore ↗' : 'Get started ↗';
}

function levelNote() {
  const subj = (profile && (profile.bachelor_subject_normalized || profile.bachelor_subject_raw)) || '';
  const subjPart = studyLevel() === 'masters' && subj
    ? ` · Subject: <strong>${escapeHtml(subj)}</strong>`
    : '';
  return `<div class="level-note"><span>🎓 Showing <strong>${levelText()} programs only</strong> based on your current profile${subjPart}.</span><button type="button" onclick="editProfile()">Edit profile</button></div>`;
}

function clearFormErrors() {
  const banner = get('formErrors');
  banner.textContent = '';
  banner.hidden = true;
  document.querySelectorAll('.field-error').forEach(el => {
    el.textContent = '';
  });
  document.querySelectorAll('#profileForm .field.has-error').forEach(el => {
    el.classList.remove('has-error');
  });
}

function applyServerErrors(errors) {
  clearFormErrors();
  const banner = get('formErrors');
  const generalMessages = [];

  for (const [fieldName, entries] of Object.entries(errors || {})) {
    const messages = (entries || []).map(item => item.message).filter(Boolean);
    if (!messages.length) continue;

    if (fieldName === '__all__') {
      generalMessages.push(...messages);
      continue;
    }

    const errorEl = document.querySelector(`[data-error-for="${fieldName}"]`);
    if (errorEl) {
      errorEl.textContent = messages.join(' ');
      const wrapper = errorEl.closest('.field');
      if (wrapper) wrapper.classList.add('has-error');
    } else {
      generalMessages.push(...messages);
    }
  }

  if (generalMessages.length) {
    banner.textContent = generalMessages.join(' ');
    banner.hidden = false;
  }
}

function populateFormFromProfile(data) {
  if (!data) return;
  const form = get('profileForm');
  for (const field of form.elements) {
    if (field.name && field.name !== 'csrfmiddlewaretoken' && Object.hasOwn(data, field.name)) {
      field.value = data[field.name] || '';
    }
  }
}

async function loadCurrentProfile() {
  const url = document.body.dataset.profileUrl;
  if (!url) return null;
  try {
    const response = await fetch(url, {
      credentials: 'same-origin',
      cache: 'no-store'
    });
    if (!response.ok) return null;
    const data = await response.json();
    profile = data && data.has_profile ? data : null;
    updateProfileAccess();
    if (profileValid()) {
      get('greeting').textContent = (profile.first_name || 'future explorer') + '.';
      populateFormFromProfile(profile);
    }
    return profile;
  } catch (e) {
    return null;
  }
}

try {
  sessionStorage.removeItem('studyPathDemoProfile');
} catch (e) {
  /* Ignore storage access errors. */
}

const profileLoadedPromise = loadCurrentProfile();

async function go(id) {
  if (id !== 'home' && id !== 'form') {
    await profileLoadedPromise;
  }
  document.querySelectorAll('.screen').forEach(x => x.classList.remove('active'));
  get(id).classList.add('active');
  window.scrollTo({ top: 0, behavior: 'smooth' });
  if (id === 'countries') renderCountries();
  if (id === 'universities') renderUniversities();
  if (id === 'universityDetail') renderUniversity();
  if (id === 'courseDetail') renderCourse();
  if (id === 'auto') renderAuto();
}

function scrollToInfo() {
  document.getElementById('how').scrollIntoView({ behavior: 'smooth' });
}

function editProfile() {
  editingProfile = true;
  clearFormErrors();
  populateFormFromProfile(profile);
  get('form').classList.add('is-editing');
  get('formSubmitBtn').textContent = 'Save & Explore Opportunities ↗';
  go('form');
}

get('profileForm').addEventListener('submit', async e => {
  e.preventDefault();
  clearFormErrors();

  const form = e.target;
  if (!form.reportValidity()) return;

  const bachelorInput = get('bachelor');
  const bachelorYearInput = get('bachelorYear');
  const bachelorSubjectInput = get('bachelorSubject');
  const bachelor = bachelorInput.value.trim();
  const bachelorYear = bachelorYearInput.value.trim();
  const bachelorSubject = bachelorSubjectInput ? bachelorSubjectInput.value.trim() : '';

  if (Boolean(bachelor) !== Boolean(bachelorYear)) {
    const missing = bachelor ? bachelorYearInput : bachelorInput;
    missing.setCustomValidity(
      'Please enter both Bachelor’s CGPA and passing year, or leave both blank.'
    );
    missing.reportValidity();
    return;
  }

  if (bachelorSubject && !bachelor && !bachelorYear) {
    bachelorInput.setCustomValidity(
      'Please enter your Bachelor’s CGPA and passing year to apply Master’s subject matching, or clear Subject / Major for Bachelor’s programs.'
    );
    bachelorInput.reportValidity();
    return;
  }

  const submitBtn = get('formSubmitBtn');
  const previousBtnText = submitBtn.textContent;
  submitBtn.disabled = true;
  submitBtn.textContent = 'Saving...';

  try {
    const csrfInput = form.querySelector('input[name="csrfmiddlewaretoken"]');
    const response = await fetch(form.action, {
      method: 'POST',
      body: new FormData(form),
      credentials: 'same-origin',
      headers: {
        'X-Requested-With': 'XMLHttpRequest',
        'X-CSRFToken': csrfInput ? csrfInput.value : ''
      }
    });

    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.ok) {
      if (data && data.errors) {
        applyServerErrors(data.errors);
      } else {
        const banner = get('formErrors');
        banner.textContent = 'Could not save your profile. Please check your details and try again.';
        banner.hidden = false;
      }
      submitBtn.disabled = false;
      submitBtn.textContent = previousBtnText;
      return;
    }

    profile = data.profile;
    uniDetailCache.clear();
    if (data.catalog) {
      applyCatalogPayload(data.catalog);
    }
    updateProfileAccess();
    get('greeting').textContent = (profile.first_name || 'future explorer') + '.';
    editingProfile = false;
    get('form').classList.remove('is-editing');
    submitBtn.disabled = false;
    submitBtn.textContent = 'Explore Opportunities ↗';
    currentUni = null;
    currentCourse = null;
    await go(data.redirect_screen || 'countries');
  } catch (err) {
    const banner = get('formErrors');
    banner.textContent = 'Network error while saving your profile. Please try again.';
    banner.hidden = false;
    submitBtn.disabled = false;
    submitBtn.textContent = previousBtnText;
  }
});

for (const id of ['bachelor', 'bachelorYear', 'bachelorSubject']) {
  const el = get(id);
  if (el) {
    el.addEventListener('input', () => {
      get('bachelor').setCustomValidity('');
      get('bachelorYear').setCustomValidity('');
    });
  }
}

(function initSubjectAutocomplete() {
  const input = get('bachelorSubject');
  const listbox = get('bachelorSubjectListbox');
  if (!input || !listbox) return;

  let activeIndex = -1;
  let visibleOptions = [];
  let blurTimer = null;

  function filterSuggestions(query) {
    const q = String(query || '').trim().toLowerCase();
    const list = INITIAL_SUBJECT_SUGGESTIONS || [];
    if (!q) return list.slice(0, 14);
    const starts = [];
    const contains = [];
    for (const item of list) {
      const canon = (item.canonical_name || '').toLowerCase();
      const abbrs = (item.abbreviations || []).join(' ').toLowerCase();
      const disc = (item.discipline || '').toLowerCase();
      if (canon.startsWith(q) || (item.abbreviations || []).some(a => a.toLowerCase().startsWith(q))) {
        starts.push(item);
      } else if (canon.includes(q) || abbrs.includes(q) || disc.includes(q)) {
        contains.push(item);
      }
    }
    return starts.concat(contains).slice(0, 14);
  }

  function closeList() {
    listbox.hidden = true;
    input.setAttribute('aria-expanded', 'false');
    activeIndex = -1;
  }

  function selectItem(item) {
    input.value = item.canonical_name;
    closeList();
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function renderList(query) {
    visibleOptions = filterSuggestions(query);
    activeIndex = -1;
    if (!visibleOptions.length) {
      closeList();
      return;
    }
    listbox.innerHTML = visibleOptions.map((item, idx) => `
      <button type="button" class="subject-option" role="option" data-idx="${idx}" aria-selected="false">
        <span>${escapeHtml(item.label || item.canonical_name)}</span>
        <span class="subject-option-disc">${escapeHtml(item.discipline || '')}</span>
      </button>
    `).join('');
    listbox.hidden = false;
    input.setAttribute('aria-expanded', 'true');
  }

  function setActive(nextIdx) {
    const buttons = listbox.querySelectorAll('.subject-option');
    if (!buttons.length) return;
    if (nextIdx < 0) nextIdx = buttons.length - 1;
    if (nextIdx >= buttons.length) nextIdx = 0;
    activeIndex = nextIdx;
    buttons.forEach((btn, idx) => {
      const active = idx === activeIndex;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      if (active) btn.scrollIntoView({ block: 'nearest' });
    });
  }

  input.addEventListener('focus', () => {
    clearTimeout(blurTimer);
    renderList(input.value);
  });

  input.addEventListener('input', () => {
    renderList(input.value);
  });

  input.addEventListener('keydown', e => {
    if (listbox.hidden && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
      renderList(input.value);
    }
    if (listbox.hidden) return;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      setActive(activeIndex + 1);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      setActive(activeIndex - 1);
    } else if (e.key === 'Enter' && activeIndex >= 0 && visibleOptions[activeIndex]) {
      e.preventDefault();
      selectItem(visibleOptions[activeIndex]);
    } else if (e.key === 'Escape') {
      closeList();
    }
  });

  listbox.addEventListener('mousedown', e => {
    e.preventDefault();
    const btn = e.target.closest('.subject-option');
    if (!btn) return;
    const item = visibleOptions[Number(btn.dataset.idx)];
    if (item) selectItem(item);
  });

  input.addEventListener('blur', () => {
    blurTimer = setTimeout(closeList, 140);
  });
})();

function countryLandmarkSvg(slug) {
  const icons = {
    'australia': '<svg class="destination-landmark" aria-hidden="true" viewBox="0 0 80 60" fill="currentColor"><path d="M8 52h64v4H8zm6-4c3-14 11-24 18-29-1 10 2 20 8 29zm14 0c4-18 14-31 24-37-2 13 2 25 10 37zm18 0c3-12 10-21 17-25-2 9 1 18 7 25z"/></svg>',
    'united-kingdom': '<svg class="destination-landmark" aria-hidden="true" viewBox="0 0 64 72" fill="currentColor"><path d="M26 6h12l-2 10h4v8h4v44H20V24h4v-8h4zm4-4h4v4h-4zm2 26a5 5 0 1 0 0 10 5 5 0 0 0 0-10z"/></svg>',
    'canada': '<svg class="destination-landmark" aria-hidden="true" viewBox="0 0 60 72" fill="currentColor"><path d="M29 4h2l1 17h4v5l-3 3v39h2v4H25v-4h2V29l-3-3v-5h4zm-3 18h8v3h-8z"/></svg>',
    'new-zealand': '<svg class="destination-landmark" aria-hidden="true" viewBox="0 0 60 72" fill="currentColor"><path d="M29 4h2l1 22h5v4l-3 3v35h3v4H23v-4h3V33l-3-3v-4h5z"/></svg>',
    'malaysia': '<svg class="destination-landmark" aria-hidden="true" viewBox="0 0 76 72" fill="currentColor"><path d="M21 6l3 14h4v48H14V20h4zm30 0l3 14h4v48H44V20h4zm-23 32h20v5H28z"/></svg>',
    'south-korea': '<svg class="destination-landmark" aria-hidden="true" viewBox="0 0 64 72" fill="currentColor"><path d="M31 4h2v14h7v7l-5 4v39h5v4H24v-4h5V29l-5-4v-7h7z"/></svg>'
  };
  return icons[slug] || '';
}

function countryFlagHtml(c) {
  const fallback = escapeHtml(c.flag || '');
  if (c.flag_url) {
    return `<span class="flag-shape"><img class="flag-img" src="${escapeHtml(c.flag_url)}" alt="${escapeHtml(c.id)} national flag" loading="lazy" onerror="this.style.display='none';this.nextElementSibling.style.display='inline'"><span class="flag-fallback" style="display:none">${fallback}</span></span>`;
  }
  return `<span class="flag-shape" aria-hidden="true">${fallback}</span>`;
}

function renderCountries() {
  get('countryGrid').innerHTML = countries.map(c => `
    <button class="country destination-card" data-country="${escapeHtml(c.id)}">
      ${countryFlagHtml(c)}
      <span class="destination-copy">
        <span class="study-script">Study in</span>
        <strong class="destination-name">${escapeHtml(c.label || (c.id === 'United Kingdom' ? 'UK' : c.id))}</strong>
        <span class="destination-desc">Explore Universities &amp; Programs</span>
      </span>
      ${countryLandmarkSvg(c.slug)}
    </button>
  `).join('') + `
    <button class="country auto" id="autoCard">
      <span class="auto-symbol" aria-hidden="true">✧</span>
      <span class="auto-copy">
        <strong>Find your course automatically</strong>
        <small>Discover possibilities based on your profile</small>
      </span>
      <span class="auto-next" aria-hidden="true">→</span>
    </button>
  `;

  document.querySelectorAll('[data-country]').forEach(b => b.addEventListener('click', () => {
    currentCountry = b.dataset.country;
    get('uniSearch').value = '';
    uniPage = 1;
    go('universities');
  }));

  get('autoCard').addEventListener('click', () => go('auto'));
}

function debouncedUniSearch() {
  uniPage = 1;
  if (uniSearchTimer) clearTimeout(uniSearchTimer);
  uniSearchTimer = setTimeout(() => {
    renderUniversities();
  }, 250);
}

function renderUniversityCardsList(list, countryLabel) {
  get('uniList').innerHTML = list.length ? list.map(u => {
    const rankDisplay = u.qs_rank_display || (u.qs_ranking ? '#' + u.qs_ranking : '');
    let rankTag = '';
    if (rankDisplay) {
      rankTag = `<span class="tag">QS ${escapeHtml(rankDisplay)}${u.qs_ranking_year ? ' (' + escapeHtml(u.qs_ranking_year) + ')' : ''}</span>`;
    } else if (u.ranking_status === 'NOT_RANKED_IN_VERIFIED_EDITION') {
      rankTag = '<span class="tag">QS: Not Ranked in Edition</span>';
    }
    const relevantCount = Number.isFinite(Number(u.relevant_courses_count))
      ? Number(u.relevant_courses_count)
      : filteredCourses(u).length;
    const countLabel = `${relevantCount} Matching ${levelText()} Program(s)`;
    const rec = u.recommendation;
    const statusBadge = rec
      ? `<span class="${badgeClass(rec.overall_status)}">${escapeHtml(rec.status_label)}</span>`
      : '';
    const locationText = [u.city || u.location, u.state_province].filter(Boolean).join(', ');

    return `
      <button class="uni" data-uni="${escapeHtml(u.id)}">
        <div class="unirow">
          ${uniLogoHtml(u)}
          <div>
            <h3>${escapeHtml(u.name)}</h3>
            ${locationText ? `<p>📍 ${escapeHtml(locationText)}</p>` : `<p>🏛 ${escapeHtml(countryLabel)}</p>`}
          </div>
        </div>
        <div class="unitags">
          ${statusBadge}
          <span class="tag">${countLabel}</span>
          ${rankTag}
          <span class="tag">View courses ↗</span>
        </div>
      </button>
    `;
  }).join('') : `<div class="empty">No universities with matching ${levelText()} courses found in ${escapeHtml(countryLabel)}.</div>`;

  document.querySelectorAll('[data-uni]').forEach(b => b.addEventListener('click', () => {
    openUniversityDetail(b.dataset.uni);
  }));
}

function renderUniPagination(meta) {
  const container = get('uniPagination');
  if (!container) return;
  if (!meta || !meta.total_pages || meta.total_pages <= 1) {
    container.innerHTML = '';
    return;
  }
  container.innerHTML = `
    <div class="pagination-bar" role="navigation" aria-label="University pages">
      <span class="pagination-info">Showing page ${meta.page} of ${meta.total_pages} (${meta.total_count} recognized universities)</span>
      <div class="pagination-actions">
        <button type="button" class="pagination-btn" id="uniPrevBtn" ${meta.has_prev ? '' : 'disabled'}>← Previous</button>
        <button type="button" class="pagination-btn" id="uniNextBtn" ${meta.has_next ? '' : 'disabled'}>Next →</button>
      </div>
    </div>
  `;
  const prevBtn = get('uniPrevBtn');
  const nextBtn = get('uniNextBtn');
  if (prevBtn) {
    prevBtn.addEventListener('click', () => {
      if (meta.has_prev) {
        uniPage = Math.max(1, meta.page - 1);
        renderUniversities();
        window.scrollTo({ top: 0, behavior: 'smooth' });
      }
    });
  }
  if (nextBtn) {
    nextBtn.addEventListener('click', () => {
      if (meta.has_next) {
        uniPage = meta.page + 1;
        renderUniversities();
        window.scrollTo({ top: 0, behavior: 'smooth' });
      }
    });
  }
}

async function openUniversityDetail(uniSlug) {
  const cacheKey = `${studyLevel()}:${uniSlug}`;
  const cachedDetail = uniDetailCache.get(cacheKey);
  if (cachedDetail) {
    currentUni = cachedDetail;
    go('universityDetail');
    return;
  }
  const fallback = universityData.find(u => u.id === uniSlug) || null;
  if (fallback) {
    currentUni = fallback;
    go('universityDetail');
  }
  try {
    const res = await fetch(`/api/universities/${encodeURIComponent(uniSlug)}/`, {
      credentials: 'same-origin',
      cache: 'no-store'
    });
    if (res.ok) {
      const data = await res.json();
      if (data && data.ok && data.university) {
        uniDetailCache.set(cacheKey, data.university);
        currentUni = data.university;
        if (get('universityDetail').classList.contains('active')) {
          renderUniversity();
        } else if (!fallback) {
          go('universityDetail');
        }
      }
    }
  } catch (err) {
    /* Fallback already rendered if present. */
  }
}

async function renderUniversities() {
  const rawQuery = get('uniSearch').value.trim();
  const q = rawQuery.toLowerCase();
  const selectedCountry = countries.find(c => c.id === currentCountry);
  const countryLabel = selectedCountry ? selectedCountry.label : (currentCountry === 'United Kingdom' ? 'UK' : currentCountry);

  get('uniTitle').textContent = 'Study in ' + countryLabel + '.';
  get('uniKicker').textContent = 'EXPLORE / ' + (currentCountry || '').toUpperCase();
  get('universityLevelNote').innerHTML = levelNote() + englishMissingNoticeHtml();
  get('uniList').innerHTML = `<div class="empty">Loading matching ${escapeHtml(levelText())} universities...</div>`;
  const pag = get('uniPagination');
  if (pag) pag.innerHTML = '';

  if (uniFetchController) {
    uniFetchController.abort();
  }
  uniFetchController = new AbortController();

  const params = new URLSearchParams({
    country: currentCountry || '',
    q: rawQuery,
    page: String(uniPage),
    page_size: String(UNI_PAGE_SIZE)
  });

  try {
    const response = await fetch(`/api/universities/?${params.toString()}`, {
      credentials: 'same-origin',
      cache: 'no-store',
      signal: uniFetchController.signal
    });
    if (response.ok) {
      const payload = await response.json();
      if (payload && payload.ok && Array.isArray(payload.results)) {
        renderUniversityCardsList(payload.results, countryLabel);
        renderUniPagination(payload);
        return;
      }
    }
  } catch (err) {
    if (err && err.name === 'AbortError') return;
  }

  const fallbackList = universityData.filter(u => {
    if (u.country !== currentCountry) return false;
    const textMatch = !q
      || u.name.toLowerCase().includes(q)
      || (u.city || '').toLowerCase().includes(q)
      || (u.aliases || []).some(a => String(a).toLowerCase().includes(q));
    return textMatch && filteredCourses(u).length > 0;
  });
  renderUniversityCardsList(fallbackList, countryLabel);
  renderUniPagination(null);
}

function infoBoxHtml(label, valueHtml, fullWidth = false) {
  if (!valueHtml) return '';
  return `<div class="infobox"${fullWidth ? ' style="grid-column:1/-1"' : ''}><small>${escapeHtml(label)}</small><strong>${valueHtml}</strong></div>`;
}

function renderUniversity() {
  if (!currentUni) return;
  const qsUrl = safeHttpUrl(currentUni.qs_source_url);
  const qsChecked = currentUni.qs_last_checked_at ? ` · Checked ${escapeHtml(formatDateDMY(currentUni.qs_last_checked_at))}` : '';
  const qsVal = currentUni.qs_rank_display || (currentUni.qs_ranking ? `#${currentUni.qs_ranking}` : '');
  let qsHtml = '';
  if (qsVal) {
    qsHtml = `${escapeHtml(qsVal)}${currentUni.qs_ranking_year ? ' (' + escapeHtml(currentUni.qs_ranking_year) + ' Edition)' : ''}${qsChecked}${qsUrl ? ` · <a href="${escapeHtml(qsUrl)}" target="_blank" rel="noopener noreferrer">Official QS Source ↗</a>` : ''}`;
  } else if (currentUni.ranking_status === 'NOT_RANKED_IN_VERIFIED_EDITION') {
    qsHtml = `Not ranked in verified QS edition${qsChecked}`;
  }

  const websiteUrl = safeHttpUrl(currentUni.official_website);
  const websiteHtml = websiteUrl
    ? `<a href="${escapeHtml(websiteUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(websiteUrl)} ↗</a>`
    : '';

  const admissionUrl = safeHttpUrl(currentUni.admission_website || currentUni.international_page_url);
  const admissionHtml = admissionUrl
    ? `<a href="${escapeHtml(admissionUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(admissionUrl)} ↗</a>`
    : '';

  const applyUrl = safeHttpUrl(currentUni.application_portal_url);
  const applyHtml = applyUrl
    ? `<a href="${escapeHtml(applyUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(applyUrl)} ↗</a>`
    : '';

  const verifiedText = currentUni.last_verified_date
    ? escapeHtml(formatDateDMY(currentUni.last_verified_date))
    : '';

  const campusesList = (currentUni.campuses || [])
    .map(cp => [cp.name, cp.city, cp.state_province].filter(Boolean).join(', '))
    .filter(Boolean);
  const baseLocation = [currentUni.location || currentUni.city, currentUni.state_province].filter(Boolean).join(', ');
  const locationDisplay = campusesList.length ? campusesList.join(' | ') : baseLocation;

  const recogUrl = safeHttpUrl(currentUni.recognition_source_url);
  const recognitionHtml = currentUni.recognition_source_name
    ? (recogUrl
        ? `<a href="${escapeHtml(recogUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(currentUni.recognition_source_name)} ↗</a>`
        : escapeHtml(currentUni.recognition_source_name))
    : '';

  const uniBoxes = [
    infoBoxHtml('Campus location(s)', locationDisplay ? escapeHtml(locationDisplay) : ''),
    infoBoxHtml('QS world ranking', qsHtml),
    infoBoxHtml('Official website', websiteHtml),
    infoBoxHtml('Official international admissions', admissionHtml),
    infoBoxHtml('Official application portal', applyHtml),
    infoBoxHtml('Institutional recognition source', recognitionHtml),
    infoBoxHtml('Last verified date', verifiedText)
  ].filter(Boolean).join('');

  get('universityPanel').innerHTML = `
    <div style="display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-bottom:8px">
      ${uniLogoHtml(currentUni)}
      <div>
        <div class="eyebrow">UNIVERSITY PROFILE</div>
        <h2 style="margin:10px 0 4px">${escapeHtml(currentUni.name)}${currentUni.local_name ? ` <small style="font-weight:500;color:#687895">(${escapeHtml(currentUni.local_name)})</small>` : ''}</h2>
        <p class="secondary" style="margin:0">📍 ${escapeHtml(baseLocation ? baseLocation + ', ' + currentUni.country : currentUni.country)}</p>
      </div>
    </div>
    ${uniBoxes ? `<div class="infogrid">${uniBoxes}</div>` : ''}
    <div class="disclaimer">Confirm campus location, courses, and latest rankings directly on the official university website before applying.</div>
  `;

  get('courseLevelNote').innerHTML = levelNote() + englishMissingNoticeHtml();

  // Strict profile degree-level filtering: show Bachelor's only or Master's only.
  const courses = filteredCourses(currentUni);
  get('courseList').innerHTML = courses.length ? courses.map(c => {
    const ev = c.eligibility;
    const statusHtml = ev
      ? `<span class="${badgeClass(ev.overall_status)}">${escapeHtml(ev.status_label)}</span>`
      : '';
    const subjLabel = ev && ev.subject_category_label && ev.subject_category_label !== ev.status_label
      ? `<span class="subject-match-pill ${ev.overall_status === 'not_eligible' ? 'is-unmet' : (ev.subject_status === 'not_provided' || ev.subject_status === 'needs_verification' ? 'is-neutral' : '')}">${escapeHtml(ev.subject_category_label)}</span>`
      : '';
    const subParts = [
      c.tuition_fee ? `${c.currency ? escapeHtml(c.currency) + ' ' : ''}${escapeHtml(c.tuition_fee)}` : '',
      c.min_ielts_overall ? `IELTS ${escapeHtml(c.min_ielts_overall)}` : '',
      c.min_pte_overall ? `PTE ${escapeHtml(c.min_pte_overall)}` : '',
      c.duration ? escapeHtml(c.duration) : ''
    ].filter(Boolean);
    return `
      <div class="course" data-course="${c.id}" role="button" tabindex="0">
        <div>
          <h4>${escapeHtml(c.name)}</h4>
          ${subParts.length ? `<p>${subParts.join(' · ')}</p>` : ''}
          ${subjLabel}
        </div>
        <div style="display:flex;align-items:center;gap:10px">
          ${statusHtml}
          <span style="color:#7390de">↗</span>
        </div>
      </div>
    `;
  }).join('') : `<div class="empty">No matching ${levelText()} programs available for this university.</div>`;

  document.querySelectorAll('[data-course]').forEach(el => {
    const activate = () => {
      currentCourse = Number(el.dataset.course);
      go('courseDetail');
    };
    el.addEventListener('click', activate);
    el.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        activate();
      }
    });
  });
}

function formatIeltsRequirement(course) {
  if (!course.min_ielts_overall) return '';
  const bands = [
    ['L', course.min_ielts_listening],
    ['R', course.min_ielts_reading],
    ['W', course.min_ielts_writing],
    ['S', course.min_ielts_speaking]
  ]
    .filter(([, val]) => Boolean(val))
    .map(([label, val]) => `${label} ${escapeHtml(val)}`);

  return `Overall ${escapeHtml(course.min_ielts_overall)}${bands.length ? ' (Min bands: ' + bands.join(', ') + ')' : ''}`;
}

function formatPteRequirement(course) {
  if (!course.min_pte_overall) return '';
  return `Overall ${escapeHtml(course.min_pte_overall)}${course.min_pte_band_notes ? ' (' + escapeHtml(course.min_pte_band_notes) + ')' : ''}`;
}

function courseSectionHtml(title, boxesOrContent, rawMode = false) {
  const cleaned = Array.isArray(boxesOrContent) ? boxesOrContent.filter(Boolean).join('') : (boxesOrContent || '');
  if (!cleaned) return '';
  return `
    <div class="course-section">
      <h3>${escapeHtml(title)}</h3>
      ${rawMode ? cleaned : `<div class="infogrid">${cleaned}</div>`}
    </div>
  `;
}

function renderCourse() {
  if (!currentUni || currentCourse === null) return;
  const c = (currentUni.courses || []).find(item => item.id === Number(currentCourse));
  if (!c || programLevel(c) !== studyLevel()) {
    go('universityDetail');
    return;
  }

  const ev = c.eligibility;
  const annualFeeText = c.tuition_fee
    ? `${c.currency ? escapeHtml(c.currency) + ' ' : ''}${escapeHtml(c.tuition_fee)}${c.tuition_fee_period ? ' (' + escapeHtml(c.tuition_fee_period) + ')' : ' (annual)'}${c.tuition_academic_year ? ' · Academic Year ' + escapeHtml(c.tuition_academic_year) : ''}`
    : '';
  const totalFeeText = c.total_program_fee
    ? `${c.currency ? escapeHtml(c.currency) + ' ' : ''}${escapeHtml(c.total_program_fee)}`
    : '';
  const mandatoryFeesText = c.additional_mandatory_fees ? escapeHtml(c.additional_mandatory_fees) : '';

  const tuitionUrl = safeHttpUrl(c.tuition_source_url || (annualFeeText ? c.official_source_url : ''));
  const tuitionLinkHtml = tuitionUrl && (annualFeeText || totalFeeText || mandatoryFeesText)
    ? `<a href="${escapeHtml(tuitionUrl)}" target="_blank" rel="noopener noreferrer">Official Tuition Fee Page ↗</a>`
    : '';

  const scholarships = c.scholarships || [];
  const scholarshipItemsHtml = scholarships.length
    ? scholarships.map(s => {
        const sUrl = safeHttpUrl(s.official_website);
        return `
          <div class="scholarship-card">
            <h4>${escapeHtml(s.name)}</h4>
            ${s.amount_or_percentage ? `<p><strong>Award:</strong> ${escapeHtml(s.amount_or_percentage)}</p>` : ''}
            ${s.benefits ? `<p><strong>Benefits:</strong> ${escapeHtml(s.benefits)}</p>` : ''}
            ${s.eligibility_criteria ? `<p><strong>Eligibility Criteria:</strong> ${escapeHtml(s.eligibility_criteria)}</p>` : ''}
            ${s.deadline ? `<p><strong>Application Deadline:</strong> ${escapeHtml(s.deadline)}</p>` : ''}
            ${sUrl ? `<p><a href="${escapeHtml(sUrl)}" target="_blank" rel="noopener noreferrer">Official Scholarship Link ↗</a></p>` : ''}
          </div>
        `;
      }).join('')
    : (c.scholarship_details
        ? `<div class="scholarship-card"><p>${escapeHtml(c.scholarship_details)}</p></div>`
        : '');

  const hasVerifiedMoi = c.moi_policy && c.moi_policy !== 'unavailable';
  const moiUrl = safeHttpUrl(c.moi_source_url);
  const moiHtml = hasVerifiedMoi
    ? `${escapeHtml(c.moi_policy_label || '')}${c.moi_notes ? ' — ' + escapeHtml(c.moi_notes) : ''}${moiUrl ? ` · <a href="${escapeHtml(moiUrl)}" target="_blank" rel="noopener noreferrer">Official MOI Verification Link ↗</a>` : ''}`
    : '';

  const ieltsFormatted = formatIeltsRequirement(c);
  const pteFormatted = formatPteRequirement(c);
  const engUrl = safeHttpUrl(c.english_requirements_source_url || c.official_source_url);
  const engSourceHtml = engUrl
    ? `<a href="${escapeHtml(engUrl)}" target="_blank" rel="noopener noreferrer">Official English Requirements ↗</a>`
    : '';

  const sourceLinks = [
    ['Official Course Page', safeHttpUrl(c.official_source_url)],
    ['Official Tuition Fee Page', safeHttpUrl(c.tuition_source_url)],
    ['Official Academic Requirements', safeHttpUrl(c.entry_requirements_source_url)],
    ['Official English Language Requirements', safeHttpUrl(c.english_requirements_source_url)],
    ['Official Scholarship Page', safeHttpUrl(c.scholarship_source_url)],
    ['Official Application Page', safeHttpUrl(c.application_portal_url || currentUni.application_portal_url || currentUni.admission_website)],
    ['Official MOI Policy', safeHttpUrl(c.moi_source_url)]
  ].filter(([, url]) => Boolean(url));

  const sourceChipsHtml = sourceLinks.length
    ? `<div class="source-links">${sourceLinks.map(([label, url]) => `<a class="source-chip" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(label)} ↗</a>`).join('')}</div>`
    : '';

  const verifiedDisplay = c.verification_date ? formatDateDMY(c.verification_date) : '';

  let eligibilityHtml = '';
  if (ev) {
    const compareRows = (ev.comparisons || []).length
      ? `
        <table class="compare-table">
          <thead>
            <tr><th>Requirement</th><th>Course Minimum</th><th>Your Profile</th><th>Check</th></tr>
          </thead>
          <tbody>
            ${ev.comparisons.map(row => `
              <tr>
                <td>${escapeHtml(row.label)}</td>
                <td>${escapeHtml(row.required)}</td>
                <td>${escapeHtml(row.student)}</td>
                <td>${row.met ? '✓ Meets' : '✕ Below'}</td>
              </tr>
            `).join('')}
          </tbody>
        </table>
      `
      : '';

    const evSources = (ev.evidence_sources || []).map(u => safeHttpUrl(u)).filter(Boolean);
    const evSourceHtml = evSources.length
      ? `<p style="margin:8px 0 0;font-size:12px;color:#4f6180"><strong>Verified source:</strong> ${evSources.slice(0, 2).map(u => `<a href="${escapeHtml(u)}" target="_blank" rel="noopener noreferrer">Official Requirement Source ↗</a>`).join(' · ')}</p>`
      : '';
    const subjCategoryHtml = ev.subject_category_label
      ? `<div style="margin-top:6px"><span class="subject-match-pill ${ev.overall_status === 'not_eligible' ? 'is-unmet' : (ev.subject_status === 'not_provided' || ev.subject_status === 'needs_verification' ? 'is-neutral' : '')}">${escapeHtml(ev.subject_category_label)}</span></div>`
      : '';

    eligibilityHtml = `
      <div class="elig-panel">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
          <strong style="font-size:14px">Profile-Based Eligibility &amp; Subject Assessment</strong>
          <span class="${badgeClass(ev.overall_status)}">${escapeHtml(ev.status_label)}</span>
        </div>
        ${subjCategoryHtml}
        <p style="margin:8px 0 4px;font-size:13px;color:#21375f">${escapeHtml(ev.summary)}</p>
        ${(ev.reasons || []).length ? `<div style="margin:8px 0 2px;font-size:12px;font-weight:700;color:#31466d">Why this course matches your profile:</div><ul class="elig-reasons">${ev.reasons.map(r => `<li>${escapeHtml(r)}</li>`).join('')}</ul>` : ''}
        ${compareRows}
        ${evSourceHtml}
        <p style="margin:10px 0 0;font-size:12px;color:#4f6180"><strong>Scholarship Eligibility (Evaluated Separately):</strong> ${escapeHtml(ev.scholarship_status)} — ${escapeHtml(ev.scholarship_note)}</p>
        <p style="margin:6px 0 0;font-size:11.5px;color:#687895"><em>${escapeHtml(ev.disclaimer || DEFAULT_ADMISSION_DISCLAIMER)}</em></p>
      </div>
    `;
  }

  const requiredQualification = c.degree_level === 'masters'
    ? "Bachelor's degree / equivalent"
    : 'HSC / Higher Secondary or equivalent';
  const minResultText = c.min_hsc_gpa
    ? `Min HSC GPA ${escapeHtml(c.min_hsc_gpa)} / 5.00`
    : (c.min_bachelor_cgpa
        ? `Min Bachelor's CGPA ${escapeHtml(c.min_bachelor_cgpa)} / 4.00`
        : (c.min_gpa_cgpa
            ? `${escapeHtml(c.min_gpa_cgpa)}${c.grading_scale ? ' (' + escapeHtml(c.grading_scale) + ')' : ''}`
            : ''));

  const overviewSection = courseSectionHtml('1. Course Overview', [
    infoBoxHtml('Degree level', escapeHtml(c.degree_label || levelText())),
    infoBoxHtml('Official course code', c.program_code ? escapeHtml(c.program_code) : ''),
    infoBoxHtml('Faculty / Department', c.faculty_department ? escapeHtml(c.faculty_department) : ''),
    infoBoxHtml('Campus location', escapeHtml(c.campus || currentUni.location || '')),
    infoBoxHtml('Study mode', c.study_mode ? escapeHtml(c.study_mode) : ''),
    infoBoxHtml('Course description', c.course_overview ? escapeHtml(c.course_overview) : '', true)
  ]);

  const tuitionSection = courseSectionHtml('2. Annual Tuition Fee', [
    infoBoxHtml('Annual international student tuition fee', annualFeeText),
    infoBoxHtml('Total program fee (separate)', totalFeeText),
    infoBoxHtml('Additional mandatory fees', mandatoryFeesText),
    infoBoxHtml('Official fee source', tuitionLinkHtml)
  ]);

  const scholarshipSection = courseSectionHtml('3. Scholarships', scholarshipItemsHtml, true);

  const acadBoxes = [
    minResultText || c.academic_background_requirements || c.subject_prerequisites || c.additional_requirements
      ? infoBoxHtml('Required academic qualification', escapeHtml(requiredQualification))
      : '',
    infoBoxHtml('Minimum academic result', minResultText),
    infoBoxHtml('Required academic background', c.academic_background_requirements ? escapeHtml(c.academic_background_requirements) : ''),
    infoBoxHtml('Subject prerequisites', c.subject_prerequisites ? escapeHtml(c.subject_prerequisites) : ''),
    infoBoxHtml('Additional admission requirements', c.additional_requirements ? escapeHtml(c.additional_requirements) : '', true)
  ];
  const academicSection = courseSectionHtml('4. Academic Eligibility', acadBoxes);

  const ieltsSection = ieltsFormatted
    ? courseSectionHtml('5. IELTS Requirement', [
        infoBoxHtml('IELTS overall & individual bands', ieltsFormatted),
        infoBoxHtml('Accepted IELTS test type', c.ielts_test_type ? escapeHtml(c.ielts_test_type) : ''),
        infoBoxHtml('Official source link', engSourceHtml, true)
      ])
    : '';

  const pteSection = pteFormatted
    ? courseSectionHtml('6. PTE Requirement', [
        infoBoxHtml('PTE Academic overall & component requirements', pteFormatted),
        infoBoxHtml('Official source link', engSourceHtml)
      ])
    : '';

  const moiSection = hasVerifiedMoi
    ? courseSectionHtml('7. MOI — Medium of Instruction', [
        infoBoxHtml('MOI policy & verification', moiHtml, true)
      ])
    : '';

  const durationModeText = [c.duration, c.study_mode].filter(Boolean).map(escapeHtml).join(' · ');
  const intakeSection = courseSectionHtml('8. Intake and Duration', [
    infoBoxHtml('Available intakes', c.intake ? escapeHtml(c.intake) : ''),
    infoBoxHtml('Course duration & study mode', durationModeText),
    infoBoxHtml('Application opening date', c.application_opening_date ? escapeHtml(c.application_opening_date) : ''),
    infoBoxHtml('Application deadline', c.application_deadline ? escapeHtml(c.application_deadline) : '')
  ]);

  const sourcesBody = (verifiedDisplay ? `<p class="secondary" style="font-size:12.5px;margin-bottom:8px"><strong>Last Verified:</strong> ${escapeHtml(verifiedDisplay)}</p>` : '') + sourceChipsHtml;
  const sourcesSection = courseSectionHtml('9. Official Source and Verification Links', sourcesBody, true);

  get('coursePanel').innerHTML = `
    <div class="eyebrow">${escapeHtml(levelText().toUpperCase())} COURSE OVERVIEW</div>
    <h2 style="margin:16px 0 8px">${escapeHtml(c.name)}</h2>
    <p class="secondary">${escapeHtml(currentUni.name)} · ${escapeHtml(currentUni.country)}</p>

    ${levelNote()}
    ${eligibilityHtml}
    ${overviewSection}
    ${tuitionSection}
    ${scholarshipSection}
    ${academicSection}
    ${ieltsSection}
    ${pteSection}
    ${moiSection}
    ${intakeSection}
    ${sourcesSection}

    <div class="disclaimer" style="margin-top:18px">${escapeHtml(DEFAULT_ADMISSION_DISCLAIMER)} Always verify final details directly on the official university website.</div>
    <button class="primary" style="margin-top:20px" onclick="go('countries')">Explore other opportunities ↗</button>
  `;
}

function renderAuto() {
  const stage = studyLevel() === 'masters'
    ? 'Postgraduate (Master’s) programs'
    : 'Undergraduate (Bachelor’s) programs';

  const ieltsSummary = profile && profile.ielts_overall ? `IELTS ${escapeHtml(profile.ielts_overall)}` : 'IELTS Not Provided';
  const pteSummary = profile && profile.pte_overall ? `PTE ${escapeHtml(profile.pte_overall)}` : 'PTE Not Provided';
  const subjSummary = profile && (profile.bachelor_subject_normalized || profile.bachelor_subject_raw)
    ? ` · Major: ${escapeHtml(profile.bachelor_subject_normalized || profile.bachelor_subject_raw)}`
    : '';

  get('autoContent').innerHTML = `
    <div class="card" style="padding:24px;margin:0 0 24px">
      <div class="eyebrow">YOUR PROFILE SUMMARY</div>
      <h3 style="font-size:21px;margin:16px 0 6px">${escapeHtml((profile && profile.name) || 'Student')}</h3>
      <p class="secondary" style="font-size:13px;margin:0">${stage} · SSC GPA ${escapeHtml((profile && profile.ssc_gpa) || '—')} · HSC GPA ${escapeHtml((profile && profile.hsc_gpa) || '—')} · ${ieltsSummary} · ${pteSummary}${studyLevel() === 'masters' ? ' · Bachelor CGPA ' + escapeHtml(profile.bachelor_cgpa) + subjSummary : ''}</p>
      ${levelNote()}
      ${englishMissingNoticeHtml()}
      <div class="disclaimer">${escapeHtml(DEFAULT_ADMISSION_DISCLAIMER)}</div>
    </div>
    <div class="list">
      ${countries.map(country => {
        const countryUnis = universityData.filter(u => u.country === country.id && filteredCourses(u).length > 0);
        const totalCourses = countryUnis.reduce((total, u) => total + filteredCourses(u).length, 0);
        const eligibleCourses = countryUnis.reduce(
          (total, u) => total + filteredCourses(u).filter(c => c.eligibility && c.eligibility.overall_status === 'eligible').length,
          0
        );
        const potentialCourses = countryUnis.reduce(
          (total, u) => total + filteredCourses(u).filter(c => c.eligibility && c.eligibility.overall_status === 'potentially_eligible').length,
          0
        );
        const statusSummary = eligibleCourses > 0
          ? `<span class="elig-badge elig-eligible">${eligibleCourses} Eligible</span>`
          : (potentialCourses > 0
              ? `<span class="elig-badge elig-potentially_eligible">${potentialCourses} Potentially Eligible</span>`
              : `<span class="tag">${countryUnis.length} University(ies)</span>`);

        return `
          <button class="uni" data-auto-country="${escapeHtml(country.id)}">
            <div class="unirow">
              ${countryFlagHtml(country)}
              <div>
                <h3>${escapeHtml(country.id)}</h3>
                <p>${totalCourses} ${levelText()} program(s) across ${countryUnis.length} university(ies)</p>
              </div>
            </div>
            <div class="unitags">
              ${statusSummary}
              <span class="tag">Explore ${levelText()} programs ↗</span>
            </div>
          </button>
        `;
      }).join('')}
    </div>
  `;

  document.querySelectorAll('[data-auto-country]').forEach(x => x.addEventListener('click', () => {
    currentCountry = x.dataset.autoCountry;
    get('uniSearch').value = '';
    go('universities');
  }));
}

if (get('countries').classList.contains('active')) {
  renderCountries();
}
