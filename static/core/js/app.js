const catalogElement = document.getElementById('study-catalog-data');
const catalogPayload = catalogElement
  ? JSON.parse(catalogElement.textContent)
  : { countries: [], universities: [] };

const countries = catalogPayload.countries || [];
const universityData = catalogPayload.universities || [];

let profile = null;
let currentCountry = null;
let currentUni = null;
let currentCourse = null;
let editingProfile = false;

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

function programLevel(course) {
  if (course && typeof course === 'object' && course.degree_level) {
    return course.degree_level;
  }
  const title = typeof course === 'string' ? course : (course && course.name) || '';
  if (/^(master(?:'s)?\b|msc\b|ms\b|graduate\b|ma\b|meng\b)/i.test(title)) return 'masters';
  if (/^(bachelor(?:'s)?\b|bsc\b|bs\b|undergraduate\b|ba\b|beng\b)/i.test(title)) return 'bachelors';
  return 'unknown';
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

function updateProfileAccess() {
  get('profileAccess').classList.toggle('visible', profileValid());
  get('profileAvatar').textContent = profileValid()
    ? profile.first_name.trim().charAt(0).toUpperCase()
    : '👤';
  get('navAction').textContent = profileValid() ? 'Explore ↗' : 'Get started ↗';
}

function levelNote() {
  return `<div class="level-note"><span>🎓 Showing <strong>${levelText()} programs only</strong> based on your current profile.</span><button type="button" onclick="editProfile()">Edit profile</button></div>`;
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

// Clear any legacy Phase 1 demo sessionStorage key so personal data never stays in browser storage.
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
  get('how').scrollIntoView({ behavior: 'smooth' });
}

async function editProfile() {
  await profileLoadedPromise;
  if (!profileValid()) {
    await go('form');
    return;
  }
  clearFormErrors();
  editingProfile = true;
  get('form').classList.add('is-editing');
  get('formSubmitBtn').textContent = 'Save Profile Changes ↗';
  populateFormFromProfile(profile);
  await go('form');
}

get('profileForm').addEventListener('submit', async e => {
  e.preventDefault();
  clearFormErrors();

  const form = e.target;
  if (!form.reportValidity()) return;

  const bachelorInput = get('bachelor');
  const bachelorYearInput = get('bachelorYear');
  const bachelor = bachelorInput.value.trim();
  const bachelorYear = bachelorYearInput.value.trim();

  if (Boolean(bachelor) !== Boolean(bachelorYear)) {
    const missing = bachelor ? bachelorYearInput : bachelorInput;
    missing.setCustomValidity(
      'Please enter both Bachelor’s CGPA and passing year, or leave both blank.'
    );
    missing.reportValidity();
    return;
  }

  bachelorInput.setCustomValidity('');
  bachelorYearInput.setCustomValidity('');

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
    updateProfileAccess();
    get('greeting').textContent = (profile.first_name || 'future explorer') + '.';
    editingProfile = false;
    get('form').classList.remove('is-editing');
    submitBtn.disabled = false;
    submitBtn.textContent = 'Explore Opportunities ↗';
    // Start fresh at destinations so new degree filtering applies everywhere.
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

for (const id of ['bachelor', 'bachelorYear']) {
  get(id).addEventListener('input', e => e.target.setCustomValidity(''));
}

function renderCountries() {
  get('countryGrid').innerHTML = countries.map(c => `
    <button class="country destination-card" data-country="${escapeHtml(c.id)}">
      <span class="flag-shape" aria-hidden="true">${escapeHtml(c.flag)}</span>
      <span class="destination-copy">
        <span class="study-script">Study in</span>
        <strong class="destination-name">${escapeHtml(c.label || (c.id === 'United Kingdom' ? 'UK' : c.id))}</strong>
        <span class="destination-desc">Explore Universities &amp; Programs</span>
      </span>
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
    go('universities');
  }));

  get('autoCard').addEventListener('click', () => go('auto'));
}

function renderUniversities() {
  const q = get('uniSearch').value.toLowerCase();
  const list = universityData.filter(
    u => u.country === currentCountry && u.name.toLowerCase().includes(q) && filteredCourses(u).length > 0
  );
  const selectedCountry = countries.find(c => c.id === currentCountry);
  const countryLabel = selectedCountry ? selectedCountry.label : (currentCountry === 'United Kingdom' ? 'UK' : currentCountry);

  get('uniTitle').textContent = 'Study in ' + countryLabel + '.';
  get('uniKicker').textContent = 'EXPLORE / ' + (currentCountry || '').toUpperCase();
  get('universityLevelNote').innerHTML = levelNote();

  get('uniList').innerHTML = list.length ? list.map(u => {
    const rankTag = u.qs_ranking
      ? `QS #${escapeHtml(u.qs_ranking)}${u.qs_ranking_year ? ' (' + escapeHtml(u.qs_ranking_year) + ')' : ''}`
      : 'QS ranking: verify live data';
    const demoLabel = u.is_demo ? 'demo ' : '';
    return `
      <button class="uni" data-uni="${escapeHtml(u.id)}">
        <div class="unirow">
          <div class="unilogo">${escapeHtml(u.name.replace(/^The /, '').split(' ').map(w => w[0]).slice(0, 2).join(''))}</div>
          <div>
            <h3>${escapeHtml(u.name)}</h3>
            <p>📍 ${escapeHtml(u.location)}</p>
          </div>
        </div>
        <div class="unitags">
          <span class="tag">${filteredCourses(u).length} ${demoLabel}${levelText()} program(s)</span>
          <span class="tag">${rankTag}</span>
          <span class="tag">View courses ↗</span>
        </div>
      </button>
    `;
  }).join('') : `<div class="empty">No ${levelText()} programs found for this search.</div>`;

  document.querySelectorAll('[data-uni]').forEach(b => b.addEventListener('click', () => {
    currentUni = universityData.find(u => u.id === b.dataset.uni);
    go('universityDetail');
  }));
}

function renderUniversity() {
  if (!currentUni) return;
  const qsText = currentUni.qs_ranking
    ? `#${escapeHtml(currentUni.qs_ranking)}${currentUni.qs_ranking_year ? ' (' + escapeHtml(currentUni.qs_ranking_year) + ' edition)' : ''}`
    : 'Awaiting verified current ranking';
  const websiteUrl = safeHttpUrl(currentUni.official_website);
  const websiteHtml = websiteUrl
    ? `<a href="${escapeHtml(websiteUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(websiteUrl)} ↗</a>`
    : 'Official website link pending';
  const verifiedText = currentUni.last_verified_date
    ? escapeHtml(currentUni.last_verified_date)
    : 'Not yet verified';

  get('universityPanel').innerHTML = `
    <div class="eyebrow">UNIVERSITY PROFILE${currentUni.is_demo ? ' · DEMO RECORD' : ''}</div>
    <h2 style="margin:20px 0 10px">${escapeHtml(currentUni.name)}</h2>
    <p class="secondary">📍 ${escapeHtml(currentUni.location)}, ${escapeHtml(currentUni.country)}</p>
    <div class="infogrid">
      <div class="infobox">
        <small>Campus location</small>
        <strong>${escapeHtml(currentUni.location)}</strong>
      </div>
      <div class="infobox">
        <small>QS world ranking</small>
        <strong>${qsText}</strong>
      </div>
      <div class="infobox">
        <small>Official website</small>
        <strong>${websiteHtml}</strong>
      </div>
      <div class="infobox">
        <small>Last verified date</small>
        <strong>${verifiedText}</strong>
      </div>
    </div>
    <div class="disclaimer">${
      currentUni.is_demo
        ? 'Demonstration university record for testing. Blank fields are intentionally left unpopulated—confirm location, courses, and rankings from official sources before publishing.'
        : 'Confirm location, courses, and latest rankings directly on the official university website before making admission decisions.'
    }</div>
  `;

  get('courseLevelNote').innerHTML = levelNote();
  const courses = filteredCourses(currentUni);
  get('courseList').innerHTML = courses.length ? courses.map(c => `
    <div class="course" data-course="${c.id}" role="button" tabindex="0">
      <div>
        <h4>${escapeHtml(c.name)}</h4>
        <p>View program information and requirements</p>
      </div>
      <span style="color:#7390de">↗</span>
    </div>
  `).join('') : `<div class="empty">No ${levelText()} programs available.</div>`;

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
  if (!course.min_ielts_overall) {
    return 'Official score requirement pending';
  }
  const bands = [
    ['L', course.min_ielts_listening],
    ['R', course.min_ielts_reading],
    ['W', course.min_ielts_writing],
    ['S', course.min_ielts_speaking]
  ]
    .filter(([, val]) => Boolean(val))
    .map(([label, val]) => `${label} ${escapeHtml(val)}`);

  return `Overall ${escapeHtml(course.min_ielts_overall)}${bands.length ? ' (Min: ' + bands.join(', ') + ')' : ''}`;
}

function renderCourse() {
  if (!currentUni || currentCourse === null) return;
  const c = (currentUni.courses || []).find(item => item.id === Number(currentCourse));
  if (!c || programLevel(c) !== studyLevel()) {
    go('universityDetail');
    return;
  }

  const feeText = c.tuition_fee
    ? `${c.currency ? escapeHtml(c.currency) + ' ' : ''}${escapeHtml(c.tuition_fee)}${c.tuition_academic_year ? ' (' + escapeHtml(c.tuition_academic_year) + ')' : ''}`
    : 'Official fee data not yet added';

  const scholarshipText = c.scholarship_details
    ? escapeHtml(c.scholarship_details)
    : 'Not listed — check official opportunities';

  const academicParts = [];
  if (c.min_gpa_cgpa) {
    academicParts.push(
      `Min GPA/CGPA ${escapeHtml(c.min_gpa_cgpa)}${c.grading_scale ? ' (' + escapeHtml(c.grading_scale) + ')' : ''}`
    );
  }
  if (c.academic_background_requirements) {
    academicParts.push(escapeHtml(c.academic_background_requirements));
  }
  const academicText = academicParts.length ? academicParts.join(' · ') : 'Program-specific criteria pending';

  const intakeDurationParts = [c.intake, c.duration].filter(Boolean).map(escapeHtml);
  const intakeDurationText = intakeDurationParts.length
    ? intakeDurationParts.join(' · ')
    : 'Verify on university website';

  const sourceUrl = safeHttpUrl(c.official_source_url);
  const sourceParts = [];
  if (sourceUrl) {
    sourceParts.push(`<a href="${escapeHtml(sourceUrl)}" target="_blank" rel="noopener noreferrer">Official program link ↗</a>`);
  }
  if (c.verification_date) {
    sourceParts.push(`Verified ${escapeHtml(c.verification_date)}`);
  }
  const sourceText = sourceParts.length ? sourceParts.join(' · ') : 'Official source & verification date pending';

  get('coursePanel').innerHTML = `
    <div class="eyebrow">${levelText().toUpperCase()} COURSE OVERVIEW${c.is_demo ? ' · DEMO RECORD' : ''}</div>
    <h2 style="margin:20px 0 8px">${escapeHtml(c.name)}</h2>
    <p class="secondary">${escapeHtml(currentUni.name)} · ${escapeHtml(currentUni.country)}</p>
    ${levelNote()}
    <div class="infogrid">
      <div class="infobox">
        <small>Annual tuition fee</small>
        <strong>${feeText}</strong>
      </div>
      <div class="infobox">
        <small>Scholarships</small>
        <strong>${scholarshipText}</strong>
      </div>
      <div class="infobox">
        <small>Academic eligibility</small>
        <strong>${academicText}</strong>
      </div>
      <div class="infobox">
        <small>IELTS requirement</small>
        <strong>${formatIeltsRequirement(c)}</strong>
      </div>
      <div class="infobox">
        <small>Campus</small>
        <strong>${escapeHtml(currentUni.location)}</strong>
      </div>
      <div class="infobox">
        <small>Intake &amp; duration</small>
        <strong>${intakeDurationText}</strong>
      </div>
      <div class="infobox" style="grid-column:1/-1">
        <small>Official source &amp; verification</small>
        <strong>${sourceText}</strong>
      </div>
    </div>
    <div class="disclaimer">${
      c.is_demo
        ? 'Demonstration program record for testing. Any unpopulated fees, scholarships, eligibility, duration, or intake values are intentionally left blank—never use demo placeholders to make admission decisions.'
        : 'Confirm fees, scholarships, intake deadlines, and full admission criteria directly on the official university page before applying.'
    }</div>
    <button class="primary" style="margin-top:20px" onclick="go('countries')">Explore other opportunities ↗</button>
  `;
}

function renderAuto() {
  const stage = studyLevel() === 'masters'
    ? 'Postgraduate (Master’s) programs'
    : 'Undergraduate (Bachelor’s) programs';

  get('autoContent').innerHTML = `
    <div class="card" style="padding:24px;margin:0 0 24px">
      <div class="eyebrow">YOUR PROFILE SUMMARY</div>
      <h3 style="font-size:21px;margin:16px 0 6px">${escapeHtml((profile && profile.name) || 'Student')}</h3>
      <p class="secondary" style="font-size:13px;margin:0">${stage} · HSC GPA ${escapeHtml((profile && profile.hsc_gpa) || '—')} · IELTS ${escapeHtml((profile && profile.ielts_overall) || '—')}${studyLevel() === 'masters' ? ' · Bachelor CGPA ' + escapeHtml(profile.bachelor_cgpa) : ''}</p>
      ${levelNote()}
      <div class="disclaimer">This view currently filters programs by degree level only. Rule-based eligibility matching against verified admission criteria will be added in a later phase.</div>
    </div>
    <div class="list">
      ${countries.map(country => {
        const count = universityData
          .filter(u => u.country === country.id)
          .reduce((total, u) => total + filteredCourses(u).length, 0);
        return `
          <button class="uni" data-auto-country="${escapeHtml(country.id)}">
            <div class="unirow">
              <div class="flag" style="margin:0">${escapeHtml(country.flag)}</div>
              <div>
                <h3>${escapeHtml(country.id)}</h3>
                <p>${count} ${levelText()} program(s) available to explore</p>
              </div>
            </div>
            <div class="unitags">
              <span class="tag">Explore ${levelText()} programs ↗</span>
              <span class="tag">Eligibility: not assessed</span>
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
