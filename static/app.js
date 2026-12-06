const state={posts:[],trends:[],selected:null,month:new Date(new Date().getFullYear(),new Date().getMonth(),1),search:'',expandedDate:null,showAllTrends:false};
const $=id=>document.getElementById(id);
async function api(url,opts={}){const r=await fetch(url,{headers:{'Content-Type':'application/json'},...opts});let d={};try{d=await r.json()}catch{}if(!r.ok)throw Error(d.detail||'Request failed');return d}
function localISO(d){return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`}
function parseDate(s){return new Date(s)}
function fmtDate(s){return parseDate(s).toLocaleDateString('en-IN',{day:'numeric',month:'short',year:'numeric'})}
function fmtTime(s){return parseDate(s).toLocaleTimeString('en-IN',{hour:'numeric',minute:'2-digit'})}
function esc(s){return String(s ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function filteredPosts(){return state.posts.filter(p=>!state.search||`${p.topic} ${p.caption} ${(p.hashtags||[]).join(' ')}`.toLowerCase().includes(state.search))}
function render(d){state.posts=d.posts||[];state.trends=d.trends||[];const posts=filteredPosts();const counts=d.counts||{};
 $('scheduled-count').textContent=(counts.approved||0)+(counts.scheduled||0)+(counts.publishing||0);
 $('published-count').textContent=counts.published??state.posts.filter(p=>p.status==='published').length;
 $('trend-count').textContent=state.trends.length; $('pending-count').textContent=counts.pending_approval??state.posts.filter(p=>p.status==='pending_approval').length;
 renderCalendar(posts);renderTrends();renderChart();if(state.selected&&state.posts.some(p=>p.id===state.selected))selectPost(state.selected);else if(!state.selected){const first=posts.find(p=>p.scheduled_at?.slice(0,7)===localISO(state.month).slice(0,7));if(first)selectPost(first.id)}
}
function renderCalendar(posts){const y=state.month.getFullYear(),m=state.month.getMonth();$('month-label').textContent=state.month.toLocaleDateString('en-US',{month:'long',year:'numeric'});const first=new Date(y,m,1),start=new Date(y,m,1-first.getDay()),today=localISO(new Date());let html='';for(let i=0;i<42;i++){const day=new Date(start);day.setDate(start.getDate()+i);const iso=localISO(day),dayPosts=posts.filter(p=>(p.scheduled_at||'').slice(0,10)===iso).sort((a,b)=>a.scheduled_at.localeCompare(b.scheduled_at));html+=`<div class="day ${day.getMonth()!==m?'outside':''} ${iso===today?'today':''} ${dayPosts.length?'has-posts':''}" data-date="${iso}"><button class="day-number" onclick="selectDate('${iso}')">${day.getDate()}</button>${dayPosts.length?`<span class="day-count">${dayPosts.length} post${dayPosts.length===1?'':'s'}</span>`:''}<div class="day-posts">${dayPosts.slice(0,state.expandedDate===iso?dayPosts.length:3).map(p=>`<button class="post-card ${state.selected===p.id?'chosen':''}" onclick="selectPost(${p.id})" title="${esc(p.topic)}  ${fmtTime(p.scheduled_at)}">${p.image_url?`<img src="${esc(p.image_url)}" alt="Post image">`:'<div class="no-image"></div>'}<span class="platform-mark"></span><small>${fmtTime(p.scheduled_at)}</small></button>`).join('')}${dayPosts.length>3?`<button class="more-posts" onclick="toggleDay('${iso}')">${state.expandedDate===iso?'Show less':`+${dayPosts.length-3} more`}</button>`:''}</div></div>`}$('calendar-grid').innerHTML=html}
function toggleDay(iso){
    state.expandedDate = state.expandedDate === iso ? null : iso;
    renderCalendar(filteredPosts());
}
function selectDate(iso){const p=state.posts.filter(x=>(x.scheduled_at||'').slice(0,10)===iso).sort((a,b)=>a.scheduled_at.localeCompare(b.scheduled_at));if(p.length)selectPost(p[0].id);else{$('detail-content').innerHTML=`<div class="empty-state">No posts scheduled for ${fmtDate(iso)}.</div>`;$('detail-status').textContent='No posts';$('detail-status').className='status'}}
function selectPost(id){state.selected=id;const p=state.posts.find(x=>x.id===id);if(!p)return;renderCalendar(filteredPosts());$('detail-status').textContent=labelStatus(p.status);$('detail-status').className='status '+statusClass(p.status);$('detail-content').innerHTML=`${p.image_url?`<img class="detail-image" src="${esc(p.image_url)}" alt="Instagram post preview">`:'<div class="image-placeholder"></div>'}<div class="platform-row"><span class="ig-icon"></span><span class="platform-name">Instagram</span><span class="topic-pill">${esc(p.topic)}</span></div><p class="caption">${esc(p.caption)}</p><div class="hashtags">${(p.hashtags||[]).map(t=>'#'+esc(t)).join(' ')}</div><div class="detail-meta"><div> &nbsp;${fmtDate(p.scheduled_at)}  ${fmtTime(p.scheduled_at)}</div><div> &nbsp;${esc(p.topic)}</div>${p.error?`<div class="error-text">${esc(p.error)}</div>`:''}</div><div class="detail-actions">${p.status==='pending_approval'?`<button class="outline-btn" onclick="rejectPost(${p.id})"> Reject</button><button class="outline-btn approve" onclick="approvePost(${p.id})"> Approve</button>`:''}${p.status!=='published'?`<button class="primary publish-btn" onclick="publishNow(${p.id})">Post Now </button>`:'<div class="published-note"> Published to Instagram</div>'}</div>`}
function labelStatus(s){return ({pending_approval:'Pending Approval',approved:'Approved',scheduled:'Scheduled',published:'Published',failed:'Failed',rejected:'Rejected',publishing:'Publishing'})[s]||s}
function statusClass(s){return s==='published'?'published':s==='approved'?'approved':s==='failed'?'failed':'pending'}
function clearSelection(){state.selected=null;$('detail-content').innerHTML='<div class="empty-state">Select a post from the calendar to view its details.</div>';$('detail-status').textContent='Select a post';$('detail-status').className='status'}
function changeMonth(n){state.expandedDate=null;state.month=new Date(state.month.getFullYear(),state.month.getMonth()+n,1);renderCalendar(filteredPosts())}
function goToday(){
state.expandedDate=null;
state.month=new Date(new Date().getFullYear(),new Date().getMonth(),1);
renderCalendar(filteredPosts())
}
function applySearch(v){state.search=v.trim().toLowerCase();renderCalendar(filteredPosts())}
function renderTrends(){$('trend-list').innerHTML=state.trends.slice(0,state.showAllTrends?state.trends.length:5).map((t,i)=>`<div class="trend-row"><span class="trend-thumb" style="display:none">${['','','','',''][i%5]}</span><div class="trend-copy"><b>${esc(t.topic)}</b><small>${esc(t.source||'Trending source')}</small></div><strong> ${Math.max(1,Math.min(99,Number(t.score)||75))}%</strong></div>`).join('')||'<div class="empty-state">No trends discovered yet.</div>'}
function renderChart(){const counts=Array(14).fill(0);const now=new Date();state.posts.forEach(p=>{const d=parseDate(p.scheduled_at),diff=Math.floor((d-now)/(86400000));if(diff>=-13&&diff<=0)counts[13+diff]++});$('chart-bars').innerHTML=counts.map((n,i)=>`<span title="${n} posts" style="height:${Math.max(8,Math.min(100,n*10))}%"></span>`).join('')}
async function load(){try{render(await api('/api/dashboard'))}catch(e){console.error(e)}}
async function runAutopilot(){try{await api('/api/autopilot/run',{method:'POST'});alert('Trend discovery and post generation started. Refresh shortly to see new posts.')}catch(e){alert(e.message)}}
function toggleAllTrends(){state.showAllTrends=!state.showAllTrends;renderTrends();const b=document.querySelector('#trends .section-head .link-btn');if(b)b.textContent=state.showAllTrends?'Show Less ?':'View All ?'}
async function refreshTrends(){try{await api('/api/trends/refresh',{method:'POST'});await load()}catch(e){alert(e.message)}}
async function approvePost(id){try{await api(`/api/posts/${id}/approve`,{method:'POST'});state.selected=id;await load()}catch(e){alert(e.message)}}
async function rejectPost(id){if(!confirm('Reject this post?'))return;try{await api(`/api/posts/${id}/reject`,{method:'POST'});state.selected=null;await load()}catch(e){alert(e.message)}}
async function publishNow(id){if(!confirm('Publish this selected post to Instagram now? This action will publish immediately.'))return;try{await api(`/api/posts/${id}/publish-now`,{method:'POST'});state.selected=id;await load()}catch(e){alert(e.message)}}
load();setInterval(load,20000);


function renderPostsPage(container) {
    container.style.display = 'block';
    const statuses = ['all','pending_approval','scheduled','approved','published','failed','rejected'];
    const current = window.postsFilter || 'all';
    const posts = state.posts.filter(p => current === 'all' || p.status === current);
    const counts = {
        all: state.posts.length,
        pending_approval: state.posts.filter(p => p.status === 'pending_approval').length,
        scheduled: state.posts.filter(p => ['scheduled','approved','publishing'].includes(p.status)).length,
        published: state.posts.filter(p => p.status === 'published').length,
        failed: state.posts.filter(p => p.status === 'failed').length
    };
    const names = {
        all:'All Posts', pending_approval:'Pending Approval',
        scheduled:'Scheduled', approved:'Approved',
        published:'Published', failed:'Failed', rejected:'Rejected'
    };
    container.style.cssText = 'display:block;background:transparent;border:0;padding:0;min-height:300px;';
    container.innerHTML = `
      <div class="posts-page">
        <div class="posts-summary">
          <div class="posts-stat"><b>${counts.all}</b><small>Total Posts</small></div>
          <div class="posts-stat"><b>${counts.pending_approval}</b><small>Awaiting Approval</small></div>
          <div class="posts-stat"><b>${counts.scheduled}</b><small>Scheduled</small></div>
          <div class="posts-stat"><b>${counts.published}</b><small>Published</small></div>
          <div class="posts-stat"><b>${counts.failed}</b><small>Failed</small></div>
        </div>
        <div class="posts-toolbar">
          <div class="posts-filters">
            ${statuses.map(x => `<button class="posts-filter ${current===x?'active':''}" onclick="filterPosts('${x}')">${names[x]}</button>`).join('')}
          </div>
          <button class="primary" onclick="load()">Refresh Posts</button>
        </div>
        <div class="posts-list">
          ${posts.map(p => `
            <article class="posts-item">
              ${p.image_url ? `<img src="${esc(p.image_url)}" alt="Post image">` : '<div class="posts-item-placeholder">?</div>'}
              <div class="posts-item-body">
                <div class="posts-item-top">
                  <span class="posts-item-topic">${esc(p.topic || 'Untitled Post')}</span>
                  <span class="posts-item-status ${statusClass(p.status)}">${labelStatus(p.status)}</span>
                </div>
                <p class="posts-item-caption">${esc(p.caption || '')}</p>
                <div class="hashtags">${(p.hashtags||[]).map(t=>'#'+esc(t)).join(' ')}</div>
                <div class="posts-item-meta">${p.scheduled_at ? esc(fmtDate(p.scheduled_at))+' ? '+esc(fmtTime(p.scheduled_at)) : 'No schedule assigned'}</div>
                ${p.error ? `<div class="error-text">${esc(p.error)}</div>` : ''}
                <div class="posts-item-actions">
                  ${p.status==='pending_approval' ? `<button class="approve" onclick="approvePost(${p.id})">Approve</button><button onclick="rejectPost(${p.id})">Reject</button>` : ''}
                  ${p.status!=='published' && p.status!=='rejected' ? `<button class="publish" onclick="publishNow(${p.id})">Post Now</button>` : ''}
                  <button onclick="selectPost(${p.id});location.hash='#calendar'">View Details</button>
                </div>
              </div>
            </article>`).join('')}
          ${posts.length ? '' : '<div class="posts-empty">No posts found in this category.</div>'}
        </div>
      </div>`;
}
window.filterPosts = function(status) {
    window.postsFilter = status;
    const container = document.querySelector('.route-placeholder');
    if (container && location.hash === '#posts') renderPostsPage(container);
};

/* TREDPILOT  SIDEBAR PAGE NAVIGATION */
(function () {
    const main = document.querySelector('.main');
    const heading = document.querySelector('.page-heading');
    const workspace = document.querySelector('.workspace');
    const bottom = document.querySelector('.bottom-grid');
    const analytics = document.querySelector('.analytics');
    const trends = document.querySelector('.trends');
    const monthControls = document.querySelector('.month-controls');
    const navLinks = document.querySelectorAll('.sidebar nav a');
    if (!main || !heading || !workspace || !bottom) return;
    const headingTitle = heading.querySelector('h1');
    const headingDescription = heading.querySelector('p');
    const pages = {
        overview: {
            title: 'Dashboard',
            description: 'Your social media performance at a glance.',
            page: 'dashboard'
        },
        calendar: {
            title: 'Calendar',
            description: 'View and manage your scheduled Instagram posts.',
            page: 'calendar'
        },
        trends: {
            title: 'Trending Topics',
            description: 'Discover trending topics and fresh content opportunities.',
            page: 'trends'
        },
        analytics: {
            title: 'Analytics',
            description: 'Track your publishing performance and activity.',
            page: 'analytics'
        },
        insights: {
            title: 'Insights',
            description: 'Your content insights and performance opportunities.',
            page: 'insights'
        },
        posts: {
            title: 'Posts',
            description: 'Manage your generated and pending posts.',
            page: 'posts'
        },
        settings: {
            title: 'Settings',
            description: 'Manage your workspace preferences.',
            page: 'settings'
        },
        connect: {
            title: 'Connect Platforms',
            description: 'Manage your connected social media platforms.',
            page: 'connect'
        },
        help: {
            title: 'Help & Support',
            description: 'TrendPilot AI help and support.',
            page: 'help'
        }
    };
    const placeholders = {
        insights: 'Content insights will appear here as publishing data becomes available.',
        posts: '',
        settings: 'Workspace settings will be available here.',
        connect: 'Instagram connection settings will be available here.',
        help: 'Help and support information will be available here.'
    };
    const placeholder = document.createElement('section');
    placeholder.className = 'route-placeholder panel';
    placeholder.style.cssText =
        'display:none;background:#fff;border:1px solid #e9e9f0;border-radius:14px;padding:35px;min-height:300px;';
    main.insertBefore(placeholder, main.querySelector('footer'));
    function showPage() {
        const route = location.hash.replace('#', '') || 'calendar';
        const config = pages[route] || pages.calendar;
        const page = config.page;
        headingTitle.textContent = config.title;
        headingDescription.textContent = config.description;
        heading.style.display = 'flex';
        workspace.style.display = page === 'calendar' ? 'grid' : 'none';
        bottom.style.display = 'none';
        placeholder.style.display = 'none';
        if (monthControls) {
            monthControls.style.display = page === 'calendar' ? 'flex' : 'none';
        }
        if (analytics) analytics.style.display = 'none';
        if (trends) trends.style.display = 'none';
        if (page === 'dashboard') {
            bottom.style.display = 'grid';
            bottom.style.gridTemplateColumns = 'minmax(0,1fr)';
            if (analytics) analytics.style.display = 'block';
            if (trends) trends.style.display = 'block';
        }
        if (page === 'analytics') {
            bottom.style.display = 'grid';
            bottom.style.gridTemplateColumns = 'minmax(0,1fr)';
            if (analytics) analytics.style.display = 'block';
        }
        if (page === 'trends') {
            bottom.style.display = 'grid';
            bottom.style.gridTemplateColumns = 'minmax(0,1fr)';
            if (trends) trends.style.display = 'block';
        }
        if (page === 'posts') { renderPostsPage(placeholder); }
        if (placeholders[page]) {
            placeholder.style.display = 'block';
            placeholder.innerHTML =
                '<h2 style="font-size:21px;margin:0 0 12px;color:#17183e;">' +
                config.title +
                '</h2><p style="color:#70748f;line-height:1.7;">' +
                placeholders[page] +
                '</p>';
        }
        navLinks.forEach(link => {
            const target = link.getAttribute('href');
            link.classList.toggle('active', target === '#' + route);
        });
        window.scrollTo({ top: 0, behavior: 'smooth' });
    }
    navLinks.forEach(link => {
        link.addEventListener('click', function () {
            const route = this.getAttribute('href');
            if (route && route.startsWith('#')) {
                setTimeout(showPage, 0);
            }
        });
    });
    window.addEventListener('hashchange', showPage);
    if (!location.hash) {
        location.hash = '#calendar';
    } else {
        showPage();
    }
})();









