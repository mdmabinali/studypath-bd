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
  'Recommendations are based on your academic profile. English language proficiency requirements need to be confirmed.';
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
let coursePage = 1;
const COURSE_PAGE_SIZE = 20;
let uniSearchTimer = null;
let courseSearchTimer = null;
let uniFetchController = null;
let courseFetchController = null;
let autoFetchController = null;
const courseDetailCache = new Map();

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
  courseDetailCache.clear();
  resetAutoSummaryCache();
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
  return (uni.courses || []).filter(
    c => programLevel(c) === studyLevel() && (!c.eligibility || c.eligibility.is_eligible_for_display !== false)
  );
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
  if (status === 'improvement_required') return 'elig-badge elig-improvement_required';
  if (status === 'profile_incomplete') return 'elig-badge elig-profile_incomplete';
  if (status === 'insufficient_information') return 'elig-badge elig-insufficient_information';
  return 'elig-badge elig-potentially_eligible';
}

function uniInitials(name) {
  return String(name || '')
    .replace(/^The\s+/i, '')
    .split(/\s+/)
    .filter(w => w && !/^(of|the|and|&)$/i.test(w))
    .map(w => w[0])
    .slice(0, 2)
    .join('')
    .toUpperCase() || 'U';
}

function safeMediaOrHttpUrl(url) {
  const value = String(url || '').trim();
  return /^(?:\/(?:static|media)\/|https?:\/\/)/i.test(value) ? value : '';
}

function uniLogoHtml(uni) {
  const logo = safeMediaOrHttpUrl(uni.logo_url);
  const initials = escapeHtml(uniInitials(uni.name));
  if (!logo) {
    return `<div class="unilogo" aria-hidden="true">${initials}</div>`;
  }
  const darkClass = uni.logo_surface === 'dark' ? ' unilogo-dark' : '';
  return `<div class="unilogo${darkClass}"><img src="${escapeHtml(logo)}" alt="${escapeHtml(uni.name)} logo" width="48" height="48" loading="lazy" decoding="async" data-initials="${initials}" data-surface="${escapeHtml(uni.logo_surface || '')}" onload="detectLogoSurface(this)" onerror="handleLogoError(this)"></div>`;
}

function handleLogoError(img) {
  if (!img || !img.parentElement) return;
  const parent = img.parentElement;
  parent.classList.remove('unilogo-dark');
  parent.classList.add('unilogo-fallback');
  parent.textContent = img.dataset.initials || 'U';
}

function detectLogoSurface(img) {
  if (!img || !img.parentElement) return;
  if (img.complete && img.naturalWidth === 0) {
    handleLogoError(img);
    return;
  }
  if (img.dataset.surface === 'dark') return;
  try {
    const src = img.currentSrc || img.src || '';
    if (!src.startsWith(window.location.origin) && !src.startsWith('/')) return;
    const canvas = document.createElement('canvas');
    canvas.width = 24;
    canvas.height = 24;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    ctx.drawImage(img, 0, 0, 24, 24);
    const data = ctx.getImageData(0, 0, 24, 24).data;
    let visible = 0;
    let bright = 0;
    for (let i = 0; i < data.length; i += 4) {
      if (data[i + 3] < 40) continue;
      visible++;
      const lum = 0.2126 * data[i] + 0.7152 * data[i + 1] + 0.0722 * data[i + 2];
      if (lum > 222) bright++;
    }
    if (visible > 0 && bright / visible >= 0.85) {
      img.parentElement.classList.add('unilogo-dark');
    }
  } catch (e) {
    /* Ignore cross-origin canvas restrictions. */
  }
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
  if (id !== 'universityDetail') {
    if (courseFetchController) courseFetchController.abort();
    if (courseSearchTimer) clearTimeout(courseSearchTimer);
  }
  if (id !== 'universities') {
    if (uniFetchController) uniFetchController.abort();
    if (uniSearchTimer) clearTimeout(uniSearchTimer);
  }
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
    const saveUrl = form.action + (form.action.includes('?') ? '&' : '?') + 'slim=1';
    const response = await fetch(saveUrl, {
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
    courseDetailCache.clear();
    resetAutoSummaryCache();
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
    listbox.classList.remove('is-up');
    listbox.style.maxHeight = '';
    input.setAttribute('aria-expanded', 'false');
    activeIndex = -1;
  }

  function positionList() {
    if (listbox.hidden) return;
    const inputRect = input.getBoundingClientRect();
    const navEl = document.querySelector('nav.nav, header');
    const topGuard = navEl ? Math.max(navEl.getBoundingClientRect().bottom + 8, 12) : 12;
    const form = input.closest('form');
    const footEl = form ? form.querySelector('.formfoot') : null;
    const footerGuard = footEl ? footEl.getBoundingClientRect().top - 10 : window.innerHeight - 12;
    const maxBottom = Math.min(window.innerHeight - 12, footerGuard);
    const spaceBelow = Math.floor(maxBottom - (inputRect.bottom + 6));
    const spaceAbove = Math.floor((inputRect.top - 6) - topGuard);

    if (spaceBelow < 150 && spaceAbove > spaceBelow) {
      listbox.classList.add('is-up');
      listbox.style.maxHeight = `${Math.max(100, Math.min(220, spaceAbove))}px`;
    } else {
      listbox.classList.remove('is-up');
      listbox.style.maxHeight = `${Math.max(96, Math.min(220, spaceBelow))}px`;
    }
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
    positionList();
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
    blurTimer = setTimeout(closeList, 90);
  });

  document.addEventListener('pointerdown', e => {
    if (listbox.hidden) return;
    if (!e.target.closest('.subject-combobox')) {
      closeList();
    }
  });

  document.addEventListener('focusin', e => {
    if (listbox.hidden) return;
    if (!e.target.closest('.subject-combobox')) {
      closeList();
    }
  });

  const parentForm = input.closest('form');
  if (parentForm) {
    parentForm.addEventListener('submit', closeList);
  }

  window.addEventListener('resize', positionList);
  window.addEventListener('scroll', positionList, { passive: true });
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

function locationLabel(...parts) {
  const seen = new Set();
  return parts.filter(Boolean).join(',').split(',').map(part => part.trim()).filter(part => {
    const key = part.toLowerCase();
    if (!key || seen.has(key)) return false;
    seen.add(key);
    return true;
  }).join(', ');
}

function hasMatchingCourse(u) {
  // The API count is post-filter and covers all pages, including partial programs.
  if (u.relevant_courses_count != null) return Number(u.relevant_courses_count) > 0;
  if (u.recommendation?.total_courses_count != null) return Number(u.recommendation.total_courses_count) > 0;
  return filteredCourses(u).some(c => c.eligibility?.result_group !== 'excluded');
}

function renderUniversityCardsList(list, countryLabel) {
  list = list.filter(hasMatchingCourse);
  get('uniList').innerHTML = list.length ? list.map(u => {
    const rankDisplay = u.qs_rank_display || (u.qs_ranking ? '#' + u.qs_ranking : '');
    let rankTag = '';
    if (rankDisplay) {
      rankTag = `<span class="tag">QS ${escapeHtml(rankDisplay)}${u.qs_ranking_year ? ' (' + escapeHtml(u.qs_ranking_year) + ')' : ''}</span>`;
    } else if (u.ranking_status === 'NOT_RANKED_IN_VERIFIED_EDITION') {
      rankTag = '<span class="tag">QS: Not Ranked in Edition</span>';
    }
    const rec = u.recommendation;
    const verifiedCnt = rec ? Number(rec.verified_matches_count || 0) : 0;
    const potentialCnt = rec ? Number(rec.potential_matches_count || 0) : 0;
    const totalAvail = Number(u.relevant_courses_count ?? rec?.total_courses_count ?? filteredCourses(u).length);
    const countTags = [];
    if (verifiedCnt > 0) countTags.push(`<span class="elig-badge elig-eligible">${verifiedCnt} Verified Match</span>`);
    if (potentialCnt > 0) countTags.push(`<span class="elig-badge elig-potentially_eligible">${potentialCnt} Potential Match</span>`);
    countTags.push(`<span class="tag">${totalAvail} ${levelText()} Courses</span>`);
    const locationText = locationLabel(u.city || u.location, u.state_province);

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
          ${countTags.join('')}
          ${rankTag}
          <span class="tag tag-action">View courses ↗</span>
        </div>
      </button>
    `;
  }).join('') : `<div class="empty">No matching courses were found for your current profile in this destination. You can update your profile or explore another destination.<div style="margin-top:12px;display:flex;gap:10px;justify-content:center;flex-wrap:wrap"><button type="button" class="pagination-btn" onclick="editProfile()">Edit profile</button><button type="button" class="pagination-btn" onclick="go('countries')">Explore destinations</button></div></div>`;

  document.querySelectorAll('[data-uni]').forEach(b => b.addEventListener('click', () => {
    openUniversityDetail(list.find(u => u.id === b.dataset.uni));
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

function debouncedCourseSearch() {
  coursePage = 1;
  if (courseSearchTimer) clearTimeout(courseSearchTimer);
  courseSearchTimer = setTimeout(() => {
    renderUniversityCourses();
  }, 220);
}

function openUniversityDetail(university) {
  if (!university) return;
  if (courseSearchTimer) clearTimeout(courseSearchTimer);
  coursePage = 1;
  const searchEl = get('courseSearch');
  if (searchEl) searchEl.value = '';

  // Both catalog and list responses already use _serialize_university_dict.
  // Keep the paginated courses separate from the original catalog object.
  currentUni = { ...university };
  go('universityDetail');
}

async function renderUniversities() {
  const rawQuery = get('uniSearch').value.trim();
  const q = rawQuery.toLowerCase();
  const selectedCountry = countries.find(c => c.id === currentCountry);
  const countryLabel = selectedCountry ? selectedCountry.label : (currentCountry === 'United Kingdom' ? 'UK' : currentCountry);

  get('uniTitle').textContent = 'Study in ' + countryLabel + '.';
  get('uniKicker').textContent = 'EXPLORE / ' + (currentCountry || '').toUpperCase();
  get('universityLevelNote').innerHTML = levelNote();
  get('uniList').innerHTML = `<div class="empty">Loading matching ${escapeHtml(levelText())} universities...</div>`;
  const pag = get('uniPagination');
  if (pag) pag.innerHTML = '';

  if (uniFetchController) {
    uniFetchController.abort();
  }
  uniFetchController = new AbortController();
  const { signal } = uniFetchController;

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
      signal
    });
    if (response.ok) {
      const payload = await response.json();
      if (signal.aborted) return;
      if (payload && payload.ok && Array.isArray(payload.results)) {
        renderUniversityCardsList(payload.results, countryLabel);
        renderUniPagination(payload);
        return;
      }
    }
  } catch (err) {
    if (err && err.name === 'AbortError') return;
  }

  if (signal.aborted) return;
  const fallbackList = universityData.filter(u => {
    if (u.country !== currentCountry) return false;
    const textMatch = !q
      || u.name.toLowerCase().includes(q)
      || (u.city || '').toLowerCase().includes(q)
      || (u.aliases || []).some(a => String(a).toLowerCase().includes(q));
    return textMatch && filteredCourses(u).length > 0;
  });
  if (!fallbackList.some(hasMatchingCourse)) {
    const list = get('uniList');
    list.innerHTML = '<div class="empty">Could not load universities. <button type="button" class="pagination-btn">Try again</button></div>';
    list.querySelector('button').addEventListener('click', renderUniversities);
    return;
  }
  renderUniversityCardsList(fallbackList, countryLabel);
  renderUniPagination(null);
}

function publishedValue(value) {
  const text = String(value ?? '').trim();
  return !!text && !/^(?:unknown|unavailable|n\/a|[-—]|not (?:yet )?(?:published|listed|available|provided|specified|verified)(?: on (?:the )?official portal)?|more info(?:rmation)? required|requirements? need(?:s)? verification|fee not published|pending verification)\.?$/i.test(text);
}

function showAssessment(item, label) {
  return item && item.status_color !== 'grey' && publishedValue(label);
}

function infoBoxHtml(label, valueHtml, fullWidth = false) {
  if (!publishedValue(valueHtml)) return '';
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

  const admissionUrl = [currentUni.admission_website, currentUni.international_page_url]
    .map(safeHttpUrl)
    .find(url => url && url.replace(/\/+$/, '') !== websiteUrl.replace(/\/+$/, ''));
  const admissionHtml = admissionUrl
    ? `<a href="${escapeHtml(admissionUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(admissionUrl)} ↗</a>`
    : '';

  const rawUniApplyUrl = safeHttpUrl(currentUni.application_portal_url);
  const applyUrl = (
    rawUniApplyUrl
    && !/\/accommodation\b/i.test(rawUniApplyUrl)
    && !(studyLevel() === 'masters' && /\/(?:honours|honors|apply-undergraduate|apply-research-degree|phd)(?:\/|$|\?)/i.test(rawUniApplyUrl))
    && !(studyLevel() === 'bachelors' && /\/(?:masters?|postgraduate|apply-postgraduate|apply-research-degree|phd)(?:\/|$|\?)/i.test(rawUniApplyUrl))
  ) ? rawUniApplyUrl : '';
  const applyHtml = applyUrl
    ? `<a href="${escapeHtml(applyUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(applyUrl)} ↗</a>`
    : '';

  const verifiedText = currentUni.last_verified_date
    ? escapeHtml(formatDateDMY(currentUni.last_verified_date))
    : '';

  const campusesList = (currentUni.campuses || [])
    .map(cp => locationLabel(cp.name, cp.city, cp.state_province))
    .filter(Boolean);
  const baseLocation = locationLabel(currentUni.location || currentUni.city, currentUni.state_province);
  const locationDisplay = campusesList.length ? campusesList.join(' | ') : baseLocation;

  const recogUrl = safeHttpUrl(currentUni.recognition_source_url);
  const recognitionHtml = currentUni.recognition_source_name
    ? (recogUrl
        ? `<a href="${escapeHtml(recogUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(currentUni.recognition_source_name)} ↗</a>`
        : escapeHtml(currentUni.recognition_source_name))
    : '';

  const uniBoxes = [
    infoBoxHtml('Campus location(s)', locationDisplay ? escapeHtml(locationDisplay) : ''),
    infoBoxHtml('Official website', websiteHtml),
    infoBoxHtml('QS world ranking', qsHtml),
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
        <p class="secondary" style="margin:0">📍 ${escapeHtml(locationLabel(baseLocation, currentUni.country))}</p>
      </div>
    </div>
    ${uniBoxes ? `<div class="infogrid">${uniBoxes}</div>` : ''}
    <div class="disclaimer">Confirm campus location, courses, and latest rankings directly on the official university website before applying.</div>
  `;

  get('courseLevelNote').innerHTML = levelNote();
  renderUniversityCourses();
}

function renderCourseCardsHtml(courses) {
  const renderCourseCard = c => {
    const ev = c.eligibility;
    const statusHtml = ev && publishedValue(ev.status_label) && ev.result_group !== 'verification'
      ? `<span class="${badgeClass(ev.overall_status)}">${escapeHtml(ev.status_label)}</span>`
      : '';
    const isNeutralSubj = ev && (
      ev.subject_status === 'not_provided'
      || ev.subject_status === 'needs_verification'
      || ev.result_group === 'verification'
    );
    const subjLabel = ev && !isNeutralSubj && publishedValue(ev.subject_category_label) && ev.subject_category_label !== ev.status_label && ev.subject_status !== 'unmet'
      ? `<span class="subject-match-pill ${isNeutralSubj ? 'is-neutral' : ''}">${escapeHtml(ev.subject_category_label)}</span>`
      : '';

    const feeDisplay = publishedValue(c.tuition_fee)
      ? `${c.currency ? escapeHtml(c.currency) + ' ' : ''}${escapeHtml(c.tuition_fee)}${c.tuition_fee_period ? ' / ' + escapeHtml(c.tuition_fee_period) : ''}`
      : (publishedValue(c.semester_tuition_fee)
          ? `${c.currency ? escapeHtml(c.currency) + ' ' : ''}${escapeHtml(c.semester_tuition_fee)} / sem`
          : (publishedValue(c.total_program_fee) ? `${c.currency ? escapeHtml(c.currency) + ' ' : ''}${escapeHtml(c.total_program_fee)} total` : ''));
    const engDisplay = [
      c.min_ielts_overall ? `IELTS ${escapeHtml(c.min_ielts_overall)}` : '',
      c.min_pte_overall ? `PTE ${escapeHtml(c.min_pte_overall)}` : '',
    ].filter(Boolean).join(' · ');
    const campusDisplay = c.campus;
    const metaChips = [
      feeDisplay ? `<span class="course-meta-item"><strong>Fee:</strong> ${feeDisplay}</span>` : '',
      engDisplay ? `<span class="course-meta-item"><strong>English:</strong> ${engDisplay}</span>` : '',
      publishedValue(c.duration) ? `<span class="course-meta-item"><strong>Duration:</strong> ${escapeHtml(c.duration)}</span>` : '',
      publishedValue(c.intake) ? `<span class="course-meta-item"><strong>Intake:</strong> ${escapeHtml(c.intake)}</span>` : '',
      publishedValue(campusDisplay) ? `<span class="course-meta-item">📍 ${escapeHtml(campusDisplay)}</span>` : '',
    ].filter(Boolean);
    const codeBadge = publishedValue(c.program_code) ? `<span class="course-code-pill">${escapeHtml(c.program_code)}</span>` : '';

    return `
      <div class="course" data-course="${c.id}" role="button" tabindex="0">
        <div class="course-main">
          <div class="course-title-row">
            <h4>${escapeHtml(c.name)}</h4>
            ${codeBadge}
          </div>
          ${metaChips.length ? `<div class="course-meta">${metaChips.join('')}</div>` : ''}
          ${subjLabel}
        </div>
        <div class="course-side">
          ${statusHtml}
          <span class="course-arrow" aria-hidden="true">↗</span>
        </div>
      </div>
    `;
  };

  if (!courses.length) {
    return `<div class="empty">No matching courses were found for your current profile in this university. You can clear your search, update your profile, or explore another destination.<div style="margin-top:12px;display:flex;gap:10px;justify-content:center;flex-wrap:wrap"><button type="button" class="pagination-btn" onclick="editProfile()">Edit profile</button><button type="button" class="pagination-btn" onclick="go('countries')">Explore destinations</button></div></div>`;
  }
  if (profileValid()) {
    const matchedCourses = courses.filter(c => c.eligibility?.result_group === 'matched');
    const verifyCourses = courses.filter(c => !c.eligibility || c.eligibility.result_group === 'verification');
    let groupedHtml = '';
    if (matchedCourses.length) {
      groupedHtml += `<div class="course-group-head">Verified &amp; potential matches (${matchedCourses.length} on this page)</div>`;
      groupedHtml += matchedCourses.map(renderCourseCard).join('');
    }
    if (verifyCourses.length) {
      if (matchedCourses.length) groupedHtml += `<div class="course-group-head is-verify">Other programs (${verifyCourses.length} on this page)</div>`;
      groupedHtml += verifyCourses.map(renderCourseCard).join('');
    }
    return groupedHtml;
  }
  return courses.map(renderCourseCard).join('');
}

function bindCourseCardEvents() {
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

function renderCoursePagination(meta) {
  const container = get('coursePagination');
  if (!container) return;
  if (!meta || !meta.total_pages || meta.total_pages <= 1) {
    container.innerHTML = meta && meta.total_count
      ? `<div class="pagination-bar"><span class="pagination-info">Showing ${meta.total_count} ${escapeHtml(levelText())} program(s) (${meta.verified_matches_count || 0} verified, ${meta.potential_matches_count || 0} potential)</span></div>`
      : '';
    return;
  }
  container.innerHTML = `
    <div class="pagination-bar" role="navigation" aria-label="Course pages">
      <span class="pagination-info">Page ${meta.page} of ${meta.total_pages} (${meta.total_count} displayed · ${meta.verified_matches_count || 0} verified, ${meta.potential_matches_count || 0} potential)</span>
      <div class="pagination-actions">
        <button type="button" class="pagination-btn" id="coursePrevBtn" ${meta.has_prev ? '' : 'disabled'}>← Previous</button>
        <button type="button" class="pagination-btn" id="courseNextBtn" ${meta.has_next ? '' : 'disabled'}>Next →</button>
      </div>
    </div>
  `;
  const prevBtn = get('coursePrevBtn');
  const nextBtn = get('courseNextBtn');
  if (prevBtn) {
    prevBtn.addEventListener('click', () => {
      if (meta.has_prev) {
        coursePage = Math.max(1, meta.page - 1);
        renderUniversityCourses();
        window.scrollTo({ top: 0, behavior: 'smooth' });
      }
    });
  }
  if (nextBtn) {
    nextBtn.addEventListener('click', () => {
      if (meta.has_next) {
        coursePage = meta.page + 1;
        renderUniversityCourses();
        window.scrollTo({ top: 0, behavior: 'smooth' });
      }
    });
  }
}

async function renderUniversityCourses() {
  if (!currentUni) return;
  const searchEl = get('courseSearch');
  const q = searchEl ? searchEl.value.trim() : '';
  const listEl = get('courseList');
  const pagEl = get('coursePagination');
  listEl.innerHTML = `<div class="empty">Loading ${escapeHtml(levelText())} courses...</div>`;
  if (pagEl) pagEl.innerHTML = '';

  if (courseFetchController) {
    courseFetchController.abort();
  }
  courseFetchController = new AbortController();
  const { signal } = courseFetchController;

  const params = new URLSearchParams({
    page: String(coursePage),
    page_size: String(COURSE_PAGE_SIZE),
    q
  });

  try {
    const res = await fetch(`/api/universities/${encodeURIComponent(currentUni.id)}/courses/?${params.toString()}`, {
      credentials: 'same-origin',
      cache: 'no-store',
      signal
    });
    if (res.ok) {
      const payload = await res.json();
      if (signal.aborted) return;
      if (payload && payload.ok && Array.isArray(payload.courses)) {
        currentUni.courses = payload.courses;
        for (const c of payload.courses) {
          courseDetailCache.set(`${studyLevel()}:${c.id}`, c);
        }
        listEl.innerHTML = renderCourseCardsHtml(payload.courses);
        renderCoursePagination(payload);
        bindCourseCardEvents();
        return;
      }
    }
  } catch (err) {
    if (err && err.name === 'AbortError') return;
  }

  if (signal.aborted) return;
  // A previously fetched page may belong to a different search.
  const snapshot = universityData.find(u => u.id === currentUni.id);
  const fallbackCourses = filteredCourses(snapshot || {}).filter(c => {
    if (!q) return true;
    const ql = q.toLowerCase();
    return (c.name || '').toLowerCase().includes(ql) || (c.program_code || '').toLowerCase().includes(ql);
  });
  listEl.innerHTML = '<div class="empty">Could not refresh courses. ' +
    (fallbackCourses.length ? 'Showing saved results. ' : '') +
    '<button type="button" class="pagination-btn">Try again</button></div>' +
    (fallbackCourses.length ? renderCourseCardsHtml(fallbackCourses) : '');
  listEl.querySelector('button').addEventListener('click', renderUniversityCourses);
  renderCoursePagination(null);
  bindCourseCardEvents();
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

async function renderCourse() {
  if (!currentUni || currentCourse === null) return;
  const courseId = Number(currentCourse);
  const cacheKey = `${studyLevel()}:${courseId}`;
  let c = (currentUni.courses || []).find(item => item.id === courseId) || courseDetailCache.get(cacheKey);
  if (!c) {
    get('coursePanel').innerHTML = '<div class="empty">Loading verified course details...</div>';
    try {
      const res = await fetch(`/api/courses/${courseId}/`, { credentials: 'same-origin', cache: 'no-store' });
      if (res.ok) {
        const data = await res.json();
        if (data && data.ok && data.course) {
          c = data.course;
          courseDetailCache.set(cacheKey, c);
        }
      }
    } catch (err) {
      /* Ignore transient error; fallback below */
    }
  }
  if (!c || programLevel(c) !== studyLevel()) {
    go('universityDetail');
    return;
  }

  const ev = c.eligibility;
  const annualFeeText = publishedValue(c.tuition_fee)
    ? `${c.currency ? escapeHtml(c.currency) + ' ' : ''}${escapeHtml(c.tuition_fee)}${c.tuition_fee_period ? ' (' + escapeHtml(c.tuition_fee_period) + ')' : ''}${c.tuition_academic_year ? ' · Academic Year ' + escapeHtml(c.tuition_academic_year) : ''}`
    : '';
  const semesterFeeText = publishedValue(c.semester_tuition_fee)
    ? `${c.currency ? escapeHtml(c.currency) + ' ' : ''}${escapeHtml(c.semester_tuition_fee)} (per semester)${c.tuition_academic_year ? ' · Academic Year ' + escapeHtml(c.tuition_academic_year) : ''}`
    : '';
  const totalFeeText = publishedValue(c.total_program_fee)
    ? `${c.currency ? escapeHtml(c.currency) + ' ' : ''}${escapeHtml(c.total_program_fee)} (total program)`
    : '';
  const mandatoryFeesText = publishedValue(c.additional_mandatory_fees) ? escapeHtml(c.additional_mandatory_fees) : '';
  const appFeeText = publishedValue(c.application_fee) ? escapeHtml(c.application_fee) : '';
  const depositText = publishedValue(c.initial_deposit) ? escapeHtml(c.initial_deposit) : '';

  const hasTuition = Boolean(annualFeeText || semesterFeeText || totalFeeText);
  const tuitionUrl = safeHttpUrl(c.tuition_source_url || ((annualFeeText || semesterFeeText || totalFeeText) ? c.official_source_url : ''));
  const tuitionLinkHtml = tuitionUrl && hasTuition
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

  const hasVerifiedMoi = publishedValue(c.moi_policy) && publishedValue(c.moi_policy_label);
  const moiUrl = safeHttpUrl(c.moi_source_url);
  const moiHtml = hasVerifiedMoi
    ? `${escapeHtml(c.moi_policy_label || '')}${c.moi_notes ? ' — ' + escapeHtml(c.moi_notes) : ''}${moiUrl ? ` · <a href="${escapeHtml(moiUrl)}" target="_blank" rel="noopener noreferrer">Official MOI Verification Link ↗</a>` : ''}`
    : '';

  // Keep official band thresholds even when no student bands were supplied.
  const bandRule = ev?.comparisons?.find(row => /^IELTS Band Minimums/i.test(row.label) && publishedValue(row.required));
  const directIelts = formatIeltsRequirement(c);
  const overallRule = ev?.comparisons?.find(row => /^IELTS Overall/i.test(row.label) && /^\d(?:\.\d)?$/.test(row.required));
  const ieltsFormatted = [directIelts || (overallRule ? 'Overall ' + escapeHtml(overallRule.required) : ''), bandRule && !directIelts.includes('Min bands:') ? escapeHtml(bandRule.required) : ''].filter(Boolean).join(' · ');
  const pteFormatted = formatPteRequirement(c);
  const engUrl = safeHttpUrl(c.english_requirements_source_url || bandRule?.official_source || overallRule?.official_source || c.official_source_url);
  const engSourceHtml = engUrl
    ? `<a href="${escapeHtml(engUrl)}" target="_blank" rel="noopener noreferrer">Official English Requirements ↗</a>`
    : '';

  const appLinkRaw = c.application_portal_url || currentUni.application_portal_url || currentUni.admission_website || '';
  const appLinkClean = (
    /\/accommodation\b/i.test(appLinkRaw)
    || (c.degree_level === 'bachelors' && /\/(?:masters?|postgraduate|apply-postgraduate|apply-research-degree|phd)(?:\/|$|\?)/i.test(appLinkRaw))
    || (c.degree_level === 'masters' && /\/(?:honours|honors|apply-undergraduate|apply-research-degree|phd)(?:\/|$|\?)/i.test(appLinkRaw))
  ) ? '' : appLinkRaw;
  const sourceLinks = [
    ['Official Course Page', safeHttpUrl(c.official_source_url)],
    ['Official Tuition Fee Page', hasTuition && safeHttpUrl(c.tuition_source_url)],
    ['Official Academic Requirements', safeHttpUrl(c.entry_requirements_source_url)],
    ['Official English Language Requirements', safeHttpUrl(c.english_requirements_source_url)],
    ['Official Scholarship Page', safeHttpUrl(c.scholarship_source_url)],
    ['Official Application Page', safeHttpUrl(appLinkClean)],
    ['Official MOI Policy', safeHttpUrl(c.moi_source_url)]
  ].filter(([, url]) => Boolean(url));

  const sourceChipsHtml = sourceLinks.length
    ? `<div class="source-links">${sourceLinks.map(([label, url]) => `<a class="source-chip" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(label)} ↗</a>`).join('')}</div>`
    : '';

  const verifiedDisplay = c.verification_date ? formatDateDMY(c.verification_date) : '';

  let eligibilityHtml = '';
  if (ev) {
    const statusDotMap = {
      green: 'is-green',
      amber: 'is-amber',
      red: 'is-red',
      grey: 'is-grey'
    };
    const catMap = ev.evaluation_categories || {};
    const catItems = [
      ['Academic', catMap.academic],
      ['English', catMap.english],
      ['Subject', catMap.subject],
      ['Teaching Language', catMap.teaching_language],
      ['Financial Info', hasTuition && catMap.financial]
    ].filter(([, item]) => showAssessment(item, item?.status_label));
    const categoryPillsHtml = catItems.length
      ? `<div class="elig-cat-strip">${catItems.map(([title, item]) => {
          const cls = statusDotMap[item.status_color] || 'is-grey';
          return `<span class="elig-cat-pill ${cls}" title="${escapeHtml(item.reason || '')}"><span class="elig-dot ${cls}" aria-hidden="true"></span><strong>${escapeHtml(title)}:</strong> ${escapeHtml(item.status_label || '')}</span>`;
        }).join('')}</div>`
      : '';

    const comparisons = (ev.comparisons || []).filter(row =>
      (hasTuition || row.label !== 'International Tuition & Funding') &&
      publishedValue(row.required) && showAssessment(row, row.status_text || (row.met ? 'Satisfied' : row.gap))
    );
    const compareRows = comparisons.length
      ? `
        <div class="compare-table-wrap">
          <table class="compare-table">
            <thead>
              <tr>
                <th>Requirement</th>
                <th>University Requirement</th>
                <th>Student Qualification</th>
                <th>Status</th>
                <th>Required Improvement</th>
                <th>Official Source</th>
              </tr>
            </thead>
            <tbody>
              ${comparisons.map(row => {
                const rowColor = row.status_color || (row.met ? 'green' : 'red');
                const cls = statusDotMap[rowColor] || 'is-grey';
                const statusText = row.status_text || (row.met ? 'Satisfied' : (row.gap || 'Below minimum'));
                const impText = row.required_improvement || (row.met ? 'None' : (row.gap || 'See official requirement'));
                const srcUrl = safeHttpUrl(row.official_source || row.source_url);
                const srcHtml = srcUrl
                  ? `<a href="${escapeHtml(srcUrl)}" target="_blank" rel="noopener noreferrer" class="compare-src-link">Source ↗</a>`
                  : '<span class="compare-muted">—</span>';
                const reasonHtml = row.reason
                  ? `<div class="compare-reason">${escapeHtml(row.reason)}</div>`
                  : '';
                return `
                  <tr>
                    <td data-label="Requirement"><strong>${escapeHtml(row.label)}</strong>${reasonHtml}</td>
                    <td data-label="University Requirement">${escapeHtml(row.required)}</td>
                    <td data-label="Student Qualification">${escapeHtml(row.student || '—')}</td>
                    <td data-label="Status"><span class="compare-status-pill ${cls}"><span class="elig-dot ${cls}" aria-hidden="true"></span>${escapeHtml(statusText)}</span></td>
                    <td data-label="Required Improvement">${escapeHtml(impText)}</td>
                    <td data-label="Official Source">${srcHtml}</td>
                  </tr>
                `;
              }).join('')}
            </tbody>
          </table>
        </div>
      `
      : '';

    const evSources = (ev.evidence_sources || []).map(u => safeHttpUrl(u)).filter(Boolean);
    const inheritedPols = Array.isArray(ev.inherited_policies) ? ev.inherited_policies : [];
    const scopePretty = { degree_level: 'degree-level', university: 'university-wide', faculty: 'faculty-level', department: 'department-level', campus: 'campus-level', course: 'course' };
    const inheritedHtml = inheritedPols.length
      ? `<p style="margin:6px 0 0;font-size:12px;color:#4f6180"><strong>Inherited policy evidence:</strong> ${inheritedPols.slice(0, 3).map(p => {
          const pu = safeHttpUrl(p.official_source_url);
          const sc = scopePretty[p.policy_scope] || p.policy_scope;
          const lbl = `${p.criterion || p.policy_type} (${sc})`;
          return pu ? `<a href="${escapeHtml(pu)}" target="_blank" rel="noopener noreferrer">${escapeHtml(lbl)} ↗</a>` : escapeHtml(lbl);
        }).join(' · ')}</p>`
      : '';
    const pathwayHtml = ev.pathway_option
      ? `<p style="margin:6px 0 0;font-size:12px;color:#3d5270"><strong>Pathway option:</strong> ${escapeHtml(ev.pathway_option)}</p>`
      : '';
    const evSourceHtml = (evSources.length
      ? `<p style="margin:8px 0 0;font-size:12px;color:#4f6180"><strong>Verified source:</strong> ${evSources.slice(0, 2).map(u => `<a href="${escapeHtml(u)}" target="_blank" rel="noopener noreferrer">Official Requirement Source ↗</a>`).join(' · ')}</p>`
      : '') + inheritedHtml + pathwayHtml;
    const subjCategoryHtml = publishedValue(ev.subject_category_label) && !['not_provided', 'needs_verification'].includes(ev.subject_status)
      ? `<div style="margin-top:6px"><span class="subject-match-pill ${ev.overall_status === 'not_eligible' ? 'is-unmet' : (ev.subject_status === 'not_provided' || ev.subject_status === 'needs_verification' ? 'is-neutral' : '')}">${escapeHtml(ev.subject_category_label)}</span></div>`
      : '';

    const showOverall = ev.result_group !== 'verification' && publishedValue(ev.status_label);
    if (compareRows || categoryPillsHtml || subjCategoryHtml || showOverall) eligibilityHtml = `
      <div class="elig-panel">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
          <strong style="font-size:14.5px">Profile-Based Eligibility &amp; Subject Assessment</strong>
          ${showOverall ? `<span class="${badgeClass(ev.overall_status)}">${escapeHtml(ev.status_label)}</span>` : ''}
        </div>
        ${categoryPillsHtml}
        ${subjCategoryHtml}
        ${compareRows}
        ${evSourceHtml}
        ${scholarships.length && publishedValue(ev.scholarship_status) && !/pending|unavailable|not published/i.test(ev.scholarship_status)
          ? `<p><strong>Scholarship Eligibility:</strong> ${escapeHtml(ev.scholarship_status)}</p>` : ''}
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

  const rawSections = [
    ['Course Overview, Department & Campus', [
      infoBoxHtml('Degree level', escapeHtml(c.degree_label || levelText())),
      infoBoxHtml('Teaching language', escapeHtml(c.teaching_language || '')),
      infoBoxHtml('Official course code', c.program_code ? escapeHtml(c.program_code) : ''),
      infoBoxHtml('Faculty / Department', c.faculty_department ? escapeHtml(c.faculty_department) : ''),
      infoBoxHtml('Campus location', escapeHtml(c.campus || '')),
      infoBoxHtml('Study mode', c.study_mode ? escapeHtml(c.study_mode) : ''),
      infoBoxHtml('Course description', c.course_overview ? escapeHtml(c.course_overview) : '', true)
    ], false],
    [hasTuition ? 'International Tuition Fee' : 'Other fees and deposits', [
      infoBoxHtml('International student tuition fee', annualFeeText),
      infoBoxHtml('Semester tuition fee', semesterFeeText),
      infoBoxHtml('Total program fee (separate)', totalFeeText),
      infoBoxHtml('Application fee', appFeeText),
      infoBoxHtml('Initial deposit', depositText),
      infoBoxHtml('Additional mandatory fees', mandatoryFeesText),
      infoBoxHtml('Official fee source', tuitionLinkHtml)
    ], false],
    ['Scholarship Details', scholarshipItemsHtml, true],
    ['Academic Eligibility', [
      minResultText || c.academic_background_requirements || c.subject_prerequisites || c.additional_requirements
        ? infoBoxHtml('Required academic qualification', escapeHtml(requiredQualification))
        : '',
      infoBoxHtml('Minimum academic result', minResultText),
      infoBoxHtml('Required academic background', c.academic_background_requirements ? escapeHtml(c.academic_background_requirements) : ''),
      infoBoxHtml('Subject prerequisites', c.subject_prerequisites ? escapeHtml(c.subject_prerequisites) : ''),
      infoBoxHtml('Additional admission requirements', c.additional_requirements ? escapeHtml(c.additional_requirements) : '', true)
    ], false],
    ['IELTS Requirements', ieltsFormatted ? [
      infoBoxHtml('IELTS overall & individual bands', ieltsFormatted),
      infoBoxHtml('Accepted IELTS test type', c.ielts_test_type ? escapeHtml(c.ielts_test_type) : ''),
      infoBoxHtml('Official source link', engSourceHtml, true)
    ] : [], false],
    ['PTE Requirements', pteFormatted ? [
      infoBoxHtml('PTE Academic overall & component requirements', pteFormatted),
      infoBoxHtml('Official source link', engSourceHtml)
    ] : [], false],
    ['Medium of Instruction (MOI) Policy', hasVerifiedMoi ? [
      infoBoxHtml('MOI policy & verification', moiHtml, true)
    ] : [], false],
    ['Duration, Intake and Deadlines', [
      infoBoxHtml('Available intakes', c.intake ? escapeHtml(c.intake) : ''),
      infoBoxHtml('Course duration & study mode', [c.duration, c.study_mode].filter(publishedValue).map(escapeHtml).join(' · ')),
      infoBoxHtml('Application opening date', c.application_opening_date ? escapeHtml(c.application_opening_date) : ''),
      infoBoxHtml('Application deadline', c.application_deadline ? escapeHtml(c.application_deadline) : '')
    ], false],
    [hasTuition ? 'Official Course, Admission, Fee and Application Links' : 'Official Course and Application Links', sourceChipsHtml, true],
    ['Last Verified Date', verifiedDisplay ? `<p style="font-size:13px;margin:0">Last verified on ${escapeHtml(verifiedDisplay)}</p>` : '', true]
  ];

  let secNum = 0;
  const renderedSectionsHtml = rawSections.map(([secTitle, content, rawMode]) => {
    const cleaned = Array.isArray(content) ? content.filter(Boolean).join('') : (content || '');
    if (!cleaned) return '';
    secNum += 1;
    return courseSectionHtml(`${secNum}. ${secTitle}`, cleaned, true);
  }).filter(Boolean).join('');

  get('coursePanel').innerHTML = `
    <div class="eyebrow">${escapeHtml(levelText().toUpperCase())} COURSE OVERVIEW</div>
    <h2 style="margin:16px 0 8px">${escapeHtml(c.name)}</h2>
    <p class="secondary">${escapeHtml(currentUni.name)} · ${escapeHtml(currentUni.country)}</p>

    ${levelNote()}
    ${eligibilityHtml}
    ${renderedSectionsHtml}

    <div class="disclaimer" style="margin-top:18px">${escapeHtml(DEFAULT_ADMISSION_DISCLAIMER)} Always verify final details directly on the official university website.</div>
    <button class="primary" style="margin-top:20px" onclick="go('countries')">Explore other opportunities ↗</button>
  `;
}

let autoSummaryCacheKey = '';
let autoSummaryCacheData = null;
let autoSummaryPromise = null;
let autoSummaryPromiseKey = '';

function resetAutoSummaryCache() {
  autoSummaryCacheKey = '';
  autoSummaryCacheData = null;
  autoSummaryPromise = null;
  autoSummaryPromiseKey = '';
}

function autoProfileSignature() {
  if (!profile) return 'anon';
  return [
    profile.id || '',
    profile.updated_at || '',
    profile.ssc_gpa || '',
    profile.hsc_gpa || '',
    profile.bachelor_cgpa || '',
    profile.bachelor_passing_year || '',
    profile.bachelor_subject_raw || '',
    profile.ielts_overall || '',
    profile.pte_overall || '',
    studyLevel()
  ].join('|');
}

async function renderAuto() {
  const stage = studyLevel() === 'masters'
    ? 'Postgraduate (Master’s) programs'
    : 'Undergraduate (Bachelor’s) programs';

  const ieltsSummary = profile && profile.ielts_overall ? `IELTS ${escapeHtml(profile.ielts_overall)}` : 'IELTS Not Provided';
  const pteSummary = profile && profile.pte_overall ? `PTE ${escapeHtml(profile.pte_overall)}` : 'PTE Not Provided';
  const subjSummary = profile && (profile.bachelor_subject_normalized || profile.bachelor_subject_raw)
    ? ` · Major: ${escapeHtml(profile.bachelor_subject_normalized || profile.bachelor_subject_raw)}`
    : '';

  const headerHtml = `
    <div class="card" style="padding:24px;margin:0 0 24px">
      <div class="eyebrow">YOUR PROFILE SUMMARY</div>
      <h3 style="font-size:21px;margin:16px 0 6px">${escapeHtml((profile && profile.name) || 'Student')}</h3>
      <p class="secondary" style="font-size:13px;margin:0">${stage} · SSC GPA ${escapeHtml((profile && profile.ssc_gpa) || '—')} · HSC GPA ${escapeHtml((profile && profile.hsc_gpa) || '—')} · ${ieltsSummary} · ${pteSummary}${studyLevel() === 'masters' ? ' · Bachelor CGPA ' + escapeHtml(profile.bachelor_cgpa) + subjSummary : ''}</p>
      ${levelNote()}
      ${englishMissingNoticeHtml()}
      <div class="disclaimer">${escapeHtml(DEFAULT_ADMISSION_DISCLAIMER)}</div>
    </div>
  `;

  const sig = autoProfileSignature();
  let summaryCountries = [];

  if (autoSummaryCacheKey === sig && Array.isArray(autoSummaryCacheData)) {
    summaryCountries = autoSummaryCacheData;
  } else {
    get('autoContent').innerHTML = headerHtml + '<div class="empty">Computing your profile summary across six destinations...</div>';
    if (!autoSummaryPromise || autoSummaryPromiseKey !== sig) {
      if (autoFetchController) {
        autoFetchController.abort();
      }
      autoFetchController = new AbortController();
      const { signal } = autoFetchController;
      autoSummaryPromiseKey = sig;
      autoSummaryPromise = fetch('/api/recommendations/summary/', {
        credentials: 'same-origin',
        cache: 'no-store',
        signal
      })
        .then(async res => {
          if (!res.ok) return null;
          const payload = await res.json();
          if (payload && payload.ok && Array.isArray(payload.countries)) {
            return payload.countries;
          }
          return null;
        })
        .catch(err => {
          if (err && err.name === 'AbortError') return null;
          return [];
        });
    }
    const fetched = await autoSummaryPromise;
    if (sig !== autoProfileSignature()) return;
    if (Array.isArray(fetched)) {
      autoSummaryCacheKey = sig;
      autoSummaryCacheData = fetched;
      summaryCountries = fetched;
    }
    if (autoSummaryPromiseKey === sig) {
      autoSummaryPromise = null;
    }
  }

  get('autoContent').innerHTML = headerHtml + `
    <div class="list">
      ${summaryCountries.map(country => {
        const eligibleCourses = country.eligible_courses || 0;
        const potentialCourses = country.potential_courses || 0;
        const badges = [];
        if (eligibleCourses > 0) badges.push(`<span class="elig-badge elig-eligible">${eligibleCourses} Verified Match</span>`);
        if (potentialCourses > 0) badges.push(`<span class="elig-badge elig-potentially_eligible">${potentialCourses} Potential Match</span>`);
        const statusSummary = badges.length ? badges.join(' ') : `<span class="tag">${country.universities_count} University(ies)</span>`;

        return `
          <button class="uni" data-auto-country="${escapeHtml(country.id)}">
            <div class="unirow">
              ${countryFlagHtml(country)}
              <div>
                <h3>${escapeHtml(country.id)}</h3>
                <p>${country.total_courses} ${levelText()} program(s) across ${country.universities_count} university(ies)</p>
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
    uniPage = 1;
    go('universities');
  }));
}

if (get('countries').classList.contains('active')) {
  renderCountries();
}
