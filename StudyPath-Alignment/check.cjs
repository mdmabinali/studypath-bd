// Run from repository root. No network or database required.
const assert = require('node:assert/strict'), vm = require('node:vm');
const source = require('node:fs').readFileSync('static/core/js/app.js','utf8');
function fn(name) {
  const m=source.match(new RegExp('^(?:async )?function '+name+'\\([^]*?^}', 'm'));
  assert.ok(m,name);
  return m[0];
}
const nodes={}, requests=[];
const context=vm.createContext({
  document:{getElementById:id=>nodes[id]??={value:'',classList:{add(){}}},querySelectorAll:()=>[]},
  window:{scrollTo(){}},URLSearchParams,AbortController,clearTimeout,
  profileLoadedPromise:Promise.resolve(),levelNote:()=>'',englishMissingNoticeHtml:()=>'',levelText:()=>'Bachelor',
  renderCourseCardsHtml:cs=>cs.map(c=>c.name).join(),renderCoursePagination(){},bindCourseCardEvents(){},
  studyLevel:()=>'bachelors',fetch:(url,opts)=>new Promise(resolve=>requests.push({url,opts,resolve}))
});
const run=s=>vm.runInContext(s,context);
run(source.slice(source.indexOf('let currentUni'),source.indexOf('function applyCatalogPayload'))+
['filteredCourses','uniInitials','safeMediaOrHttpUrl','uniLogoHtml','locationLabel','go','openUniversityDetail','infoBoxHtml','renderUniversity','renderUniversityCourses'].map(fn).join('\n'));
const tick=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
assert.equal(run("locationLabel('Kuala Lumpur, Malaysia','kuala lumpur','Malaysia')"),'Kuala Lumpur, Malaysia');
assert.equal(run("safeMediaOrHttpUrl('javascript:bad')"),'');
assert.match(run("uniLogoHtml({name:'University of Sydney',logo_url:'/media/u.png'})"),/data-initials="US"/);
assert.doesNotMatch(source,/\(annual\)|Annual international student tuition fee/);
run("const first={id:'a',name:'A',country:'Malaysia',official_website:'https://a.edu',admission_website:'https://a.edu/',international_page_url:'https://a.edu/apply'};openUniversityDetail(first)");
await tick();
assert.equal(requests.length,1);
assert.match(requests[0].url,/universities\/a\/courses\//);
assert.match(nodes.universityPanel.innerHTML,/a.edu\/apply/);
assert.doesNotMatch(nodes.universityPanel.innerHTML,/QS world ranking/);
run("openUniversityDetail({id:'b',name:'B',country:'UK'})");
await tick();
assert.equal(requests.length,2);
assert.equal(requests[0].opts.signal.aborted,true);
const reply=(idx,name)=>requests[idx].resolve({ok:true,json:async()=>({ok:true,courses:[{name,id:name}]})});
reply(1,'new');await tick();reply(0,'old');await tick();
assert.equal(nodes.courseList.innerHTML,'new');
assert.equal(run('currentUni.id'),'b');
assert.equal(run('courseDetailCache.size'),1);
nodes.courseList.querySelector=()=>({addEventListener(){}});
run('const universityData=[];renderUniversityCourses()');
requests[2].resolve({ok:false});await tick();
assert.match(nodes.courseList.innerHTML,/Try again/);
assert.doesNotMatch(nodes.courseList.innerHTML,/new/);
console.log('PASS: metadata, location, logo, tuition label, one course request per selection, stale response isolation');
})().catch(e=>{console.error(e);process.exitCode=1});
