const countries = [
  { id: 'Australia', flag: '🇦🇺' },
  { id: 'United Kingdom', flag: '🇬🇧' },
  { id: 'Canada', flag: '🇨🇦' },
  { id: 'New Zealand', flag: '🇳🇿' },
  { id: 'Malaysia', flag: '🇲🇾' },
  { id: 'South Korea', flag: '🇰🇷' }
];

const universityData = [
  {
    id: 'melbourne',
    name: 'The University of Melbourne',
    country: 'Australia',
    location: 'Parkville, Melbourne, Victoria',
    courses: ['Master of Information Technology', 'Bachelor of Science']
  },
  {
    id: 'monash',
    name: 'Monash University',
    country: 'Australia',
    location: 'Clayton, Melbourne, Victoria',
    courses: ['Master of Data Science', 'Bachelor of Computer Science']
  },
  {
    id: 'manchester',
    name: 'The University of Manchester',
    country: 'United Kingdom',
    location: 'Manchester, England',
    courses: ['MSc Advanced Computer Science', 'BSc Computer Science']
  },
  {
    id: 'bristol',
    name: 'University of Bristol',
    country: 'United Kingdom',
    location: 'Bristol, England',
    courses: ['MSc Data Science', 'BSc Computer Science']
  },
  {
    id: 'toronto',
    name: 'University of Toronto',
    country: 'Canada',
    location: 'Toronto, Ontario',
    courses: ['MSc Computer Science', 'Bachelor of Science']
  },
  {
    id: 'ubc',
    name: 'University of British Columbia',
    country: 'Canada',
    location: 'Vancouver, British Columbia',
    courses: ['Master of Data Science', 'BSc Computer Science']
  },
  {
    id: 'auckland',
    name: 'University of Auckland',
    country: 'New Zealand',
    location: 'Auckland',
    courses: ['Master of Information Technology', 'Bachelor of Science']
  },
  {
    id: 'otago',
    name: 'University of Otago',
    country: 'New Zealand',
    location: 'Dunedin',
    courses: ['Master of Applied Science', 'Bachelor of Science']
  },
  {
    id: 'malaya',
    name: 'Universiti Malaya',
    country: 'Malaysia',
    location: 'Kuala Lumpur',
    courses: ['Master of Computer Science', 'Bachelor of Computer Science']
  },
  {
    id: 'apu',
    name: 'Asia Pacific University of Technology & Innovation',
    country: 'Malaysia',
    location: 'Kuala Lumpur',
    courses: ['MSc in Software Engineering', 'BSc in Information Technology']
  },
  {
    id: 'kaist',
    name: 'KAIST',
    country: 'South Korea',
    location: 'Daejeon',
    courses: ['MS in Computer Science', 'BS in Computer Science']
  },
  {
    id: 'kyungsung',
    name: 'Kyungsung University',
    country: 'South Korea',
    location: 'Busan',
    courses: ['Graduate IT-related Program', 'Undergraduate IT-related Program']
  }
];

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

// All sample programs have an explicit undergraduate/postgraduate type.
// Never infer actual admission eligibility from this classification.
function programLevel(title) {
  if (/^(master(?:'s)?\b|msc\b|ms\b|graduate\b|ma\b|meng\b)/i.test(title)) return 'masters';
  if (/^(bachelor(?:'s)?\b|bsc\b|bs\b|undergraduate\b|ba\b|beng\b)/i.test(title)) return 'bachelors';
  return 'unknown';
}

function studyLevel() {
  return profile && profile.bachelor && profile.bachelorYear ? 'masters' : 'bachelors';
}

function levelText() {
  return studyLevel() === 'masters' ? "Master's" : "Bachelor's";
}

function filteredCourses(uni) {
  return uni.courses
    .map((name, index) => ({ name, index }))
    .filter(c => programLevel(c.name) === studyLevel());
}

function profileValid() {
  return !!(profile && profile.firstName && profile.lastName);
}

function updateProfileAccess() {
  get('profileAccess').classList.toggle('visible', profileValid());
  get('profileAvatar').textContent = profileValid()
    ? profile.firstName.trim().charAt(0).toUpperCase()
    : '👤';
}

function levelNote() {
  return `<div class="level-note"><span>🎓 Showing <strong>${levelText()} programs only</strong> based on your current profile.</span><button type="button" onclick="editProfile()">Edit profile</button></div>`;
}

function go(id) {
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

function editProfile() {
  if (!profileValid()) {
    go('form');
    return;
  }
  editingProfile = true;
  document.getElementById('form').classList.add('is-editing');
  get('formSubmitBtn').textContent = 'Save Profile Changes ↗';
  for (const field of get('profileForm').elements) {
    if (field.name && Object.hasOwn(profile, field.name)) {
      field.value = profile[field.name] || '';
    }
  }
  go('form');
}

// Session storage is appropriate only for this local UI demo; not a secure account database.
try {
  const saved = sessionStorage.getItem('studyPathDemoProfile');
  if (saved) {
    const parsed = JSON.parse(saved);
    if (parsed && parsed.firstName && parsed.lastName) profile = parsed;
  }
} catch (e) {
  /* Browser may block storage for local files. */
}

updateProfileAccess();
if (profileValid()) get('navAction').textContent = 'Explore ↗';

get('profileForm').addEventListener('submit', e => {
  e.preventDefault();
  if (!e.target.reportValidity()) return;

  const form = e.target;
  const bachelor = form.elements.bachelor.value.trim();
  const bachelorYear = form.elements.bachelorYear.value.trim();
  if (Boolean(bachelor) !== Boolean(bachelorYear)) {
    const missing = bachelor ? 'bachelorYear' : 'bachelor';
    form.elements[missing].setCustomValidity(
      'Please enter both Bachelor’s CGPA and passing year, or leave both blank.'
    );
    form.elements[missing].reportValidity();
    return;
  }

  for (const key of ['bachelor', 'bachelorYear']) {
    form.elements[key].setCustomValidity('');
  }

  profile = Object.fromEntries(new FormData(form).entries());
  profile.name = [profile.firstName, profile.lastName].filter(Boolean).join(' ');
  get('greeting').textContent = (profile.firstName || 'future explorer') + '.';
  get('navAction').textContent = 'Explore ↗';
  try {
    sessionStorage.setItem('studyPathDemoProfile', JSON.stringify(profile));
  } catch (e) {
    /* Ignore storage errors. */
  }
  updateProfileAccess();
  editingProfile = false;
  get('form').classList.remove('is-editing');
  get('formSubmitBtn').textContent = 'Explore Opportunities ↗';
  // Start fresh at destinations so new degree filtering applies everywhere.
  currentCourse = null;
  go('countries');
});

for (const key of ['bachelor', 'bachelorYear']) {
  get(key).addEventListener('input', e => e.target.setCustomValidity(''));
}

function renderCountries() {
  get('countryGrid').innerHTML = countries.map(c => `
    <button class="country destination-card" data-country="${c.id}">
      <span class="flag-shape" aria-hidden="true">${c.flag}</span>
      <span class="destination-copy">
        <span class="study-script">Study in</span>
        <strong class="destination-name">${c.id === 'United Kingdom' ? 'UK' : c.id}</strong>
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

  get('uniTitle').textContent = 'Study in ' + (currentCountry === 'United Kingdom' ? 'UK' : currentCountry) + '.';
  get('uniKicker').textContent = 'EXPLORE / ' + currentCountry.toUpperCase();
  get('universityLevelNote').innerHTML = levelNote();

  get('uniList').innerHTML = list.length ? list.map(u => `
    <button class="uni" data-uni="${u.id}">
      <div class="unirow">
        <div class="unilogo">${u.name.replace(/^The /, '').split(' ').map(w => w[0]).slice(0, 2).join('')}</div>
        <div>
          <h3>${escapeHtml(u.name)}</h3>
          <p>📍 ${escapeHtml(u.location)}</p>
        </div>
      </div>
      <div class="unitags">
        <span class="tag">${filteredCourses(u).length} sample ${levelText()} program(s)</span>
        <span class="tag">QS ranking: verify live data</span>
        <span class="tag">View courses ↗</span>
      </div>
    </button>
  `).join('') : `<div class="empty">No sample ${levelText()} programs found for this search.</div>`;

  document.querySelectorAll('[data-uni]').forEach(b => b.addEventListener('click', () => {
    currentUni = universityData.find(u => u.id === b.dataset.uni);
    go('universityDetail');
  }));
}

function renderUniversity() {
  if (!currentUni) return;
  get('universityPanel').innerHTML = `
    <div class="eyebrow">UNIVERSITY PROFILE</div>
    <h2 style="margin:20px 0 10px">${escapeHtml(currentUni.name)}</h2>
    <p class="secondary">📍 ${escapeHtml(currentUni.location)}, ${escapeHtml(currentUni.country)}</p>
    <div class="infogrid">
      <div class="infobox">
        <small>Campus location</small>
        <strong>${escapeHtml(currentUni.location)}</strong>
      </div>
      <div class="infobox">
        <small>QS world ranking</small>
        <strong>Awaiting verified current ranking</strong>
      </div>
    </div>
    <div class="disclaimer">University information is illustrative for interface testing. Confirm location, courses and rankings from official sources before publishing.</div>
  `;

  get('courseLevelNote').innerHTML = levelNote();
  const courses = filteredCourses(currentUni);
  get('courseList').innerHTML = courses.length ? courses.map(c => `
    <div class="course" data-course="${c.index}" role="button" tabindex="0">
      <div>
        <h4>${escapeHtml(c.name)}</h4>
        <p>View program information and requirements</p>
      </div>
      <span style="color:#7390de">↗</span>
    </div>
  `).join('') : `<div class="empty">No ${levelText()} sample programs available.</div>`;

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

function renderCourse() {
  if (!currentUni || currentCourse === null) return;
  const c = currentUni.courses[Number(currentCourse)];
  if (!c || programLevel(c) !== studyLevel()) {
    go('universityDetail');
    return;
  }

  get('coursePanel').innerHTML = `
    <div class="eyebrow">${levelText().toUpperCase()} COURSE OVERVIEW</div>
    <h2 style="margin:20px 0 8px">${escapeHtml(c)}</h2>
    <p class="secondary">${escapeHtml(currentUni.name)} · ${escapeHtml(currentUni.country)}</p>
    ${levelNote()}
    <div class="infogrid">
      <div class="infobox">
        <small>Annual tuition fee</small>
        <strong>Official fee data to be added</strong>
      </div>
      <div class="infobox">
        <small>Scholarships</small>
        <strong>Check official opportunities</strong>
      </div>
      <div class="infobox">
        <small>Academic eligibility</small>
        <strong>Program-specific criteria pending</strong>
      </div>
      <div class="infobox">
        <small>IELTS requirement</small>
        <strong>Official score requirement pending</strong>
      </div>
      <div class="infobox">
        <small>Campus</small>
        <strong>${escapeHtml(currentUni.location)}</strong>
      </div>
      <div class="infobox">
        <small>Intake &amp; duration</small>
        <strong>Verify on university website</strong>
      </div>
    </div>
    <div class="disclaimer">Prototype only. Fees, scholarships, eligibility, duration, and intake information are not populated. Never use these placeholders to make admission decisions.</div>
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
      <p class="secondary" style="font-size:13px;margin:0">${stage} · HSC GPA ${escapeHtml((profile && profile.hsc) || '—')} · IELTS ${escapeHtml((profile && profile.ielts) || '—')}${studyLevel() === 'masters' ? ' · Bachelor CGPA ' + escapeHtml(profile.bachelor) : ''}</p>
      ${levelNote()}
      <div class="disclaimer">This design demo filters programs by degree level only. It does not calculate admission eligibility or academic matching. Verified admission criteria are needed for personalized recommendations.</div>
    </div>
    <div class="list">
      ${countries.map(country => {
        const count = universityData
          .filter(u => u.country === country.id)
          .reduce((total, u) => total + filteredCourses(u).length, 0);
        return `
          <button class="uni" data-auto-country="${country.id}">
            <div class="unirow">
              <div class="flag" style="margin:0">${country.flag}</div>
              <div>
                <h3>${country.id}</h3>
                <p>${count} sample ${levelText()} programs to explore</p>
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
