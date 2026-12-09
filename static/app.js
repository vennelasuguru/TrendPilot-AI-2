const state = {
  dashboard: null, insights: null, insightsDays: 30, route: "dashboard",
  postsFilter: "all", search: "", calendarMonth: null, selectedDate: null,
  calendarView: "month", calendarPosts: [], calendarTimeZone: "Asia/Kolkata", calendarLoading: false,
  calendarError: "", calendarRequest: 0, calendarBusy: new Set(), postsBusy: new Set(),
  authenticated: false, csrfToken: "", account: null
};
const $ = (id) => document.getElementById(id);
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;" }[c]));

async function api(url, options = {}) {
  const method = String(options.method || "GET").toUpperCase();
  const headers = {"Content-Type":"application/json", ...(options.headers || {})};
  if (!["GET","HEAD","OPTIONS"].includes(method) && state.csrfToken) {
    headers["X-CSRF-Token"] = state.csrfToken;
  }
  const response = await fetch(url, { ...options, method, headers, credentials:"same-origin" });
  let data = {};
  try { data = await response.json(); } catch {}
  if (response.status === 401 && !url.startsWith("/api/auth/me")) {
    showLogin("Your session has ended. Please sign in again.");
  }
  if (!response.ok) throw new Error(data.detail || "Request failed");
  return data;
}

function showLogin(message = "") {
  state.authenticated = false;
  state.csrfToken = "";
  state.account = null;
  state.dashboard = null;
  state.insights = null;
  state.calendarPosts = [];
  $("app-content").replaceChildren();
  document.body.classList.remove("auth-pending", "authenticated");
  document.body.classList.add("auth-anonymous");
  $("auth-loading").hidden = true;
  const screen = $("auth-screen");
  const error = $("auth-error");
  if (screen) screen.hidden = false;
  if (error) {
    error.textContent = message;
    error.hidden = !message;
  }
}

function showApp(account, csrfToken) {
  state.authenticated = true;
  state.csrfToken = csrfToken;
  state.account = account;
  document.body.classList.remove("auth-pending", "auth-anonymous");
  document.body.classList.add("authenticated");
  $("auth-loading").hidden = true;
  $("auth-screen").hidden = true;
  $("instagram-username").textContent = account.username ? `@${account.username}` : "Instagram account";
  $("instagram-account-status").textContent = "Connected account";
  const avatar = $("profile-avatar");
  avatar.textContent = "IG";
  const pictureUrl = String(account.profile_picture_url || "");
  if (pictureUrl.startsWith("https://")) {
    const image = document.createElement("img");
    image.className = "avatar-photo";
    image.alt = `${account.username || "Instagram"} profile`;
    image.referrerPolicy = "no-referrer";
    image.src = pictureUrl;
    avatar.replaceChildren(image);
  }
}

async function initializeAuth() {
  const returnedError = new URLSearchParams(location.search).get("auth_error");
  if (returnedError) {
    showLogin(returnedError);
    return false;
  }
  try {
    const response = await fetch("/api/auth/me", {
      headers: {"Accept":"application/json"},
      credentials: "same-origin"
    });
    if (!response.ok) {
      showLogin();
      return false;
    }
    const auth = await response.json();
    if (!auth.authenticated) {
      showLogin(auth.reason || "");
      return false;
    }
    if (!auth.account || !auth.csrf_token) {
      showLogin("Could not verify your Instagram session. Please sign in again.");
      return false;
    }
    showApp(auth.account, auth.csrf_token);
    return true;
  } catch {
    showLogin("Could not verify your session. Check your connection and retry.");
    return false;
  }
}

async function logout() {
  try {
    await api("/api/auth/logout", {method:"POST"});
    state.dashboard = null;
    state.insights = null;
    state.calendarPosts = [];
    showLogin("You have been logged out.");
  } catch (error) {
    if (state.authenticated) showToast(error.message);
  }
}

function number(value) {
  if (value === null || value === undefined) return "Unavailable";
  const n = Number(value);
  if (!Number.isFinite(n)) return "Unavailable";
  if (n >= 1000000) return (n / 1000000).toFixed(1).replace(".0","") + "M";
  if (n >= 1000) return (n / 1000).toFixed(1).replace(".0","") + "K";
  return n.toLocaleString();
}

function dateLabel(value) {
  if (!value) return "Date unavailable";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "Date unavailable" : date.toLocaleDateString("en-IN", {day:"numeric", month:"short", year:"numeric"});
}

function timeLabel(value) {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleTimeString("en-IN", {hour:"numeric", minute:"2-digit"});
}

function scheduledTimeLabel(value) {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleTimeString("en-IN", {
    timeZone: state.calendarTimeZone || "Asia/Kolkata",
    hour:"numeric",
    minute:"2-digit"
  });
}

function scheduledDateLabel(value) {
  if (!value) return "Date unavailable";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "Date unavailable" : date.toLocaleDateString("en-IN", {
    timeZone: state.calendarTimeZone || "Asia/Kolkata",
    day:"numeric",
    month:"short",
    year:"numeric"
  });
}

function dateKeyInTimezone(value, timeZone = state.calendarTimeZone || "Asia/Kolkata") {
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone, year:"numeric", month:"2-digit", day:"2-digit"
  }).formatToParts(date);
  const part = Object.fromEntries(parts.map(item => [item.type, item.value]));
  return `${part.year}-${part.month}-${part.day}`;
}

function dateFromKey(key) {
  const [year, month, day] = key.split("-").map(Number);
  return new Date(year, month - 1, day, 12);
}

function shiftDateKey(key, amount) {
  const date = dateFromKey(key);
  date.setDate(date.getDate() + amount);
  return `${date.getFullYear()}-${String(date.getMonth()+1).padStart(2,"0")}-${String(date.getDate()).padStart(2,"0")}`;
}

function calendarDateLabel(key, options = {weekday:"long", month:"long", day:"numeric", year:"numeric"}) {
  return dateFromKey(key).toLocaleDateString("en-US", options);
}

function postCaption(post) {
  const caption = String(post.caption ?? "");
  const tags = Array.isArray(post.hashtags) ? post.hashtags : [];
  const hashtags = tags.map(tag => {
    const value = String(tag);
    return value.startsWith("#") ? value : `#${value}`;
  });
  return [caption, hashtags.join(" ")].filter(Boolean).join("\n\n");
}

function metricUnavailable(reason) {
  return `<span class="unavailable" title="${esc(reason || "Not provided by Instagram")}">Unavailable</span>`;
}

function latestMetric(series) {
  if (!Array.isArray(series) || !series.length) return null;
  const value = series[series.length - 1].value;
  return value === null || value === undefined ? null : Number(value);
}

function sumPostMetric(posts, key) {
  let sum = 0;
  let hasValue = false;
  posts.forEach(post => {
    const value = post[key];
    if (value !== null && value !== undefined && Number.isFinite(Number(value))) {
      sum += Number(value);
      hasValue = true;
    }
  });
  return hasValue ? sum : null;
}

function sumInsight(posts, key) {
  let sum = 0;
  let hasValue = false;
  posts.forEach(post => {
    const value = post.insights?.[key];
    if (value !== null && value !== undefined && Number.isFinite(Number(value))) {
      sum += Number(value);
      hasValue = true;
    }
  });
  return hasValue ? sum : null;
}

function sparkline(values = []) {
  const clean = values.filter(v => v !== null && v !== undefined).map(Number);
  if (!clean.length) return `<span class="spark unavailable-spark"></span>`;
  const max = Math.max(...clean, 1);
  const min = Math.min(...clean);
  const points = clean.map((v, i) => {
    const x = clean.length === 1 ? 50 : i * (100 / (clean.length - 1));
    const y = 35 - ((v - min) / (max - min || 1)) * 28;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(" ");
  return `<svg class="spark" viewBox="0 0 100 36" preserveAspectRatio="none" aria-hidden="true"><polyline points="${points}" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
}

function lineChart(seriesMap) {
  const keys = Object.keys(seriesMap);
  const all = keys.flatMap(key => (seriesMap[key] || []).map(p => Number(p.value)).filter(Number.isFinite));
  if (!all.length) return `<div class="chart-empty">No Instagram metric history is available for this period.</div>`;
  const max = Math.max(...all, 1);
  const width = 720, height = 220, left = 48, top = 12, right = 10, bottom = 30;
  const colors = {views:"#4f72e8", likes:"#ec4d84", comments:"#20ad74", reach:"#7551df"};
  let grid = "";
  for (let i = 0; i <= 4; i++) {
    const y = top + (height - top - bottom) * i / 4;
    grid += `<line x1="${left}" y1="${y}" x2="${width-right}" y2="${y}" stroke="#ececf4"/><text x="5" y="${y+4}" fill="#8b8da2" font-size="10">${number(Math.round(max*(4-i)/4))}</text>`;
  }
  let paths = "";
  keys.forEach(key => {
    const points = (seriesMap[key] || []).filter(p => p.value !== null && p.value !== undefined);
    if (!points.length) return;
    const pointText = points.map((p,i) => {
      const x = left + i * ((width-left-right) / Math.max(points.length-1,1));
      const y = top + (height-top-bottom) * (1 - Number(p.value)/max);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    }).join(" ");
    paths += `<polyline points="${pointText}" fill="none" stroke="${colors[key]}" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>`;
  });
  return `<svg class="line-chart" viewBox="0 0 ${width} ${height}" role="img" aria-label="Instagram performance chart">${grid}${paths}</svg>`;
}

function setConnection(data) {
  const label = $("connection-label");
  if (!label) return;
  const account = data?.account?.username;
  label.textContent = data?.connected ? (account ? `@${account} Connected` : "Instagram Connected") : "Instagram Not Connected";
  label.previousElementSibling?.classList.toggle("offline", !data?.connected);
}

async function loadInsights() {
  if (!state.authenticated) return;
  try {
    const insights = await api(`/api/instagram/insights?days=${state.insightsDays}`);
    if (!state.authenticated) return;
    state.insights = insights;
    setConnection(state.insights);
  } catch (error) {
    if (!state.authenticated) return;
    state.insights = {connected:false, reason:error.message, account:null, metrics:{}, published_posts:[], unavailable:[{metric:"account",reason:error.message}]};
    setConnection(state.insights);
  }
}

async function loadDashboard() {
  if (!state.authenticated) return;
  const previous = state.dashboard;
  const dashboard = await api("/api/dashboard");
  if (!state.authenticated) return;
  state.dashboard = dashboard;
  if (previous) {
    const knownIds = new Set(previous.posts.map(post => post.id));
    const newDrafts = state.dashboard.posts.filter(
      post => post.status === "pending_approval" && !knownIds.has(post.id)
    ).length;
    if (newDrafts) showToast(`${newDrafts} new draft${newDrafts === 1 ? "" : "s"} generated.`);
  } else if (state.dashboard.daily_run?.status === "complete" &&
             state.dashboard.daily_run.generated_count > 0) {
    showToast(`${state.dashboard.daily_run.generated_count} daily drafts are ready for review.`);
  }
  await loadInsights();
  if (!state.authenticated) return;
  if (state.route === "dashboard") renderDashboard();
  if (state.route === "posts") renderPosts();
  if (state.route === "calendar") loadCalendarPosts();
}

function showToast(message) {
  let toast = document.getElementById("draft-notification");
  if (!toast) {
    toast = document.createElement("div");
    toast.id = "draft-notification";
    toast.className = "draft-notification";
    toast.setAttribute("role", "status");
    document.body.appendChild(toast);
  }
  toast.textContent = message;
  toast.classList.add("visible");
  window.clearTimeout(toast.hideTimer);
  toast.hideTimer = window.setTimeout(() => toast.classList.remove("visible"), 6000);
}

function pageHeader(title, description, actions = "") {
  return `<section class="page-heading"><div><div class="heading-title"><span class="heading-icon">◆</span><div><h1>${title}</h1><p>${description}</p></div></div></div><div class="heading-actions">${actions}</div></section>`;
}

function dashboardSummaryCards(posts, metrics) {
  const counts = state.dashboard?.counts || {};
  const cards = [
    ["▣","Total Posts",counts.total ?? 0,null,"purple"],
    ["✓","Approved Posts",counts.approved ?? 0,null,"green"],
    ["◷","Scheduled Posts",counts.scheduled ?? 0,null,"blue"],
    ["◆","Published Posts",counts.published ?? 0,null,"pink"],
    ["×","Rejected Posts",counts.rejected ?? 0,null,"purple"],
  ];
  return cards.map(([icon,title,value,note,color]) => `<article class="summary-card ${color}"><div class="summary-icon">${icon}</div><div><b>${value === null ? metricUnavailable("Unavailable in Instagram response") : number(value)}</b><small>${title}</small></div><div class="summary-trend">${sparkline(value === null ? [] : [value])}</div></article>`).join("");
}

function renderDashboard() {
  const posts = state.insights?.published_posts || [];
  const metrics = state.insights?.metrics || {};
  const top = [...posts].sort((a,b) => {
    const av = Number(a.insights?.views ?? a.likes ?? 0);
    const bv = Number(b.insights?.views ?? b.likes ?? 0);
    return bv - av;
  })[0];
  const recent = posts.slice(0, 3);
  const trends = state.dashboard?.trends || [];
  const counts = state.dashboard?.counts || {};
  const todayGenerated = state.dashboard?.daily_generated ?? 0;
  const target = state.dashboard?.daily_target ?? 15;
  const trendRefresh = state.dashboard?.trend_last_refresh;
  $("app-content").innerHTML = `
    ${pageHeader("Welcome back, Vennela Sagar!", "Here's your Instagram performance overview",
      `<button class="primary" onclick="runExtraPost()">✦ Generate Extra Post</button><button class="secondary" onclick="navigate('calendar')">View Calendar &nbsp;→</button>`)}
    <section class="summary-grid">
      <article class="summary-card purple"><div class="summary-icon">✦</div><div><b>${todayGenerated} / ${target}</b><small>Today&apos;s Generation</small></div></article>
      <article class="summary-card green"><div class="summary-icon">✓</div><div><b>${counts.pending_approval || 0}</b><small>Pending Approval</small></div></article>
      ${dashboardSummaryCards(posts, metrics)}
      <article class="summary-card blue"><div class="summary-icon">↻</div><div><b>${trendRefresh ? dateLabel(trendRefresh) : "Starting"}</b><small>Trend Refresh</small></div></article>
      <article class="summary-card engagement"><div class="summary-icon">♛</div><div><b>${metricUnavailable("Engagement rate requires supported reach and interaction metrics")}</b><small>Engagement Rate</small></div><div class="summary-trend">${sparkline([])}</div></article>
    </section>
    <section class="dashboard-grid">
      <article class="panel performance-card">
        <div class="section-head"><div><h2>Performance Overview</h2><small>Published Instagram post performance</small></div><select class="period-select" onchange="changeInsightsDays(this.value)"><option value="7">Last 7 Days</option><option value="30" selected>Last 30 Days</option><option value="90">Last 90 Days</option></select></div>
        <div class="chart-legend"><span class="views">● Views</span><span class="likes">● Likes</span><span class="comments">● Comments</span></div>
        ${renderPostChart(posts)}
      </article>
      ${top ? renderTopPost(top) : `<article class="panel top-post-empty"><div class="section-head"><h2>Top Performing Post</h2></div><div class="empty-block">No successfully published Instagram posts are available.</div></article>`}
      <article class="panel insights-summary">
        <div class="section-head"><div><h2>Instagram Insights</h2></div><button class="link-btn" onclick="navigate('insights')">View Detailed Insights →</button></div>
        <div class="instagram-stat-grid">
          ${instagramStat("◉","Reach",latestMetric(metrics.reach))}
          ${instagramStat("◎","Impressions",latestMetric(metrics.impressions))}
          ${instagramStat("♙","Profile Visits",latestMetric(metrics.profile_views))}
          ${instagramStat("↗","Website Clicks",null)}
        </div>
      </article>
      <article class="panel recent-posts">
        <div class="section-head"><div><h2>Recent Posts</h2></div><button class="link-btn" onclick="navigate('posts')">View All →</button></div>
        <div class="recent-grid">${recent.length ? recent.map(postCardMini).join("") : '<div class="empty-block">No published posts found.</div>'}</div>
      </article>
    </section>
    <section class="panel trending-today"><div class="section-head"><div><h2>Trending Topics Today</h2></div><button class="link-btn" onclick="navigate('trends')">View More →</button></div><div class="topic-pills">${trends.slice(0,8).map(t=>`<button onclick="navigate('trends')">${esc(t.topic)}</button>`).join("") || '<span class="empty-inline">No trending topics discovered yet.</span>'}</div></section>`;
}

function instagramStat(icon, label, value) {
  return `<div class="instagram-stat"><span>${icon}</span><div><b>${value === null ? "Unavailable" : number(value)}</b><small>${label}</small></div></div>`;
}

function renderPostChart(posts) {
  if (!posts.length) return `<div class="chart-empty">No published Instagram posts are available for charting.</div>`;
  const sorted = [...posts].reverse();
  const data = {
    views: sorted.map((p,i)=>({date:i,value:p.insights?.views ?? null})),
    likes: sorted.map((p,i)=>({date:i,value:p.likes ?? null})),
    comments: sorted.map((p,i)=>({date:i,value:p.comments ?? null}))
  };
  return lineChart(data);
}

function renderTopPost(post) {
  return `<article class="panel top-post"><div class="section-head"><div><h2>Top Performing Post</h2></div><span class="top-badge">🔥 Top Post</span></div>
    <div class="top-post-body">${post.image_url ? `<img src="${esc(post.image_url)}" alt="${esc(post.topic || "Instagram post")}">` : `<div class="image-fallback">Image unavailable</div>`}<div class="top-post-info"><b>${esc(post.topic || "Instagram post")}</b><small>${dateLabel(post.published_at)}</small><div class="post-metrics"><span>◉ ${number(post.insights?.views)}</span><span>♥ ${number(post.likes)}</span><span>○ ${number(post.comments)}</span></div></div></div></article>`;
}

function postCardMini(post) {
  return `<button class="recent-post" onclick="openPostDetail(${post.post_id})">${post.image_url ? `<img src="${esc(post.image_url)}" alt="${esc(post.topic || "Instagram post")}">` : `<span class="image-fallback">No image</span>`}<span><b>${esc(post.topic || "Instagram Post")}</b><small>${esc(dateLabel(post.published_at))}</small></span></button>`;
}

async function changeInsightsDays(days) {
  state.insightsDays = Number(days);
  await loadInsights();
  if (state.route === "dashboard") renderDashboard();
  if (state.route === "insights") renderInsights();
}

function renderInsights() {
  const data = state.insights || {};
  const posts = data.published_posts || [];
  const metrics = data.metrics || {};
  const unavailableReasons = (data.unavailable || []).map(x=>`<li><b>${esc(x.metric)}</b>: ${esc(x.reason)}</li>`).join("");
  $("app-content").innerHTML = `
    ${pageHeader("Instagram Insights", data.connected ? `Last refreshed ${dateLabel(data.refreshed_at)} · ${timeLabel(data.refreshed_at)}` : "Instagram connection unavailable",
      `<div class="insight-controls"><select onchange="changeInsightsDays(this.value)"><option value="7" ${state.insightsDays===7?"selected":""}>Last 7 Days</option><option value="30" ${state.insightsDays===30?"selected":""}>Last 30 Days</option><option value="90" ${state.insightsDays===90?"selected":""}>Last 90 Days</option></select><button class="secondary" onclick="refreshInsights()">↻ Refresh Insights</button></div>`)}
    ${data.connected ? "" : `<div class="api-warning"><b>Instagram metrics unavailable</b><p>${esc(data.reason || "Reconnect Instagram and verify that the account has granted the required insights permissions.")}</p></div>`}
    ${unavailableReasons ? `<details class="permission-details"><summary>Permission or API availability details</summary><ul>${unavailableReasons}</ul></details>` : ""}
    <section class="insights-cards">
      ${insightCard("◉","Total Views",sumInsight(posts,"views"),metrics.views)}
      ${insightCard("♥","Total Likes",sumPostMetric(posts,"likes"),null)}
      ${insightCard("○","Total Comments",sumPostMetric(posts,"comments"),null)}
      ${insightCard("◎","Reach",latestMetric(metrics.reach),metrics.reach)}
    </section>
    <section class="insights-grid">
      <article class="panel performance-card"><div class="section-head"><h2>Performance Overview</h2></div><div class="chart-legend"><span class="views">● Views</span><span class="likes">● Likes</span><span class="comments">● Comments</span><span class="reach">● Reach</span></div>${renderInsightChart(posts,metrics)}</article>
      <article class="panel engagement-card"><div class="section-head"><h2>Engagement</h2></div><div class="engagement-metrics">
        ${engagementMini("Engagement Rate","Instagram Insights API does not provide a reliable account-level engagement rate in this view.")}
        ${engagementMini("Profile Visits",latestMetric(metrics.profile_views))}
        ${engagementMini("Impressions",latestMetric(metrics.impressions))}
        ${engagementMini("Accounts Engaged",latestMetric(metrics.accounts_engaged))}
      </div></article>
    </section>
    <section class="panel post-performance"><div class="section-head"><div><h2>Post Performance</h2><small>Successfully published Instagram posts</small></div></div><div class="published-grid">${posts.length ? posts.map(postPerformanceCard).join("") : `<div class="empty-block">No successfully published Instagram posts have real insights available.</div>`}</div></section>`;
}

function insightCard(icon,title,value,series) {
  const unavailable = value === null;
  return `<article class="insight-card"><span class="insight-icon">${icon}</span><div><b>${unavailable ? "Unavailable" : number(value)}</b><small>${title}</small></div><div class="summary-trend">${unavailable ? "" : sparkline((series||[]).map(p=>p.value))}</div></article>`;
}

function engagementMini(label, value) {
  const text = typeof value === "number" ? number(value) : (typeof value === "string" ? "Unavailable" : "Unavailable");
  return `<div><small>${label}</small><b>${text}</b>${typeof value === "string" ? `<p>${esc(value)}</p>` : ""}</div>`;
}

function renderInsightChart(posts, metrics) {
  const sorted = [...posts].reverse();
  const series = {
    views: sorted.map((p,i)=>({value:p.insights?.views ?? null})),
    likes: sorted.map((p,i)=>({value:p.likes ?? null})),
    comments: sorted.map((p,i)=>({value:p.comments ?? null}))
  };
  if (metrics.reach?.length) series.reach = metrics.reach;
  return lineChart(series);
}

function postPerformanceCard(post) {
  return `<article class="published-card"><div class="published-image">${post.image_url ? `<img src="${esc(post.image_url)}" alt="${esc(post.topic || "Instagram post")}">` : `<div class="image-fallback">Image unavailable</div>`}<span class="published-status">Published</span></div><div class="published-body"><b>${esc(post.topic || "Instagram Post")}</b><small>${dateLabel(post.published_at)} · ${timeLabel(post.published_at)}</small><div class="published-metrics">
    <span>◉ <b>${number(post.insights?.views)}</b><small>Views</small></span><span>♥ <b>${number(post.likes)}</b><small>Likes</small></span><span>○ <b>${number(post.comments)}</b><small>Comments</small></span><span>◎ <b>${number(post.insights?.reach)}</b><small>Reach</small></span>
  </div><button onclick="openPostDetail(${post.post_id})">View Details →</button></div></article>`;
}

async function openPostDetail(postId) {
  if (!postId) return;
  try {
    const post = await api(`/api/instagram/posts/${postId}`);
    const modal = document.createElement("div");
    modal.className = "detail-modal";
    modal.innerHTML = `<div class="detail-backdrop" onclick="this.parentElement.remove()"></div><article class="detail-dialog"><button class="detail-close" onclick="this.closest('.detail-modal').remove()">×</button><div class="detail-dialog-grid">${post.image_url ? `<img src="${esc(post.image_url)}" alt="${esc(post.topic || "Instagram post")}">` : `<div class="image-fallback">Image unavailable</div>`}<div><small class="dialog-label">Instagram post details</small><h2>${esc(post.topic || "Instagram Post")}</h2><p>${esc(post.caption || "Caption unavailable")}</p><div class="dialog-metrics">
      <span><b>${number(post.insights?.views)}</b><small>Views</small></span><span><b>${number(post.likes)}</b><small>Likes</small></span><span><b>${number(post.comments)}</b><small>Comments</small></span><span><b>${number(post.insights?.reach)}</b><small>Reach</small></span><span><b>${number(post.insights?.shares)}</b><small>Shares</small></span><span><b>${number(post.insights?.saved)}</b><small>Saves</small></span>
    </div><div class="detail-date">Published ${dateLabel(post.published_at)} ${timeLabel(post.published_at)}</div>${post.permalink ? `<a class="dialog-link" href="${esc(post.permalink)}" target="_blank" rel="noopener">Open on Instagram ↗</a>` : ""}</div></div></article>`;
    document.body.appendChild(modal);
  } catch (error) { alert(error.message); }
}

async function refreshInsights() {
  await loadInsights();
  renderInsights();
}

async function runExtraPost() {
  try {
    await api("/api/posts/generate-extra", {method:"POST"});
    const existingIds = new Set((state.dashboard?.posts || []).map(post => post.id));
    showToast("Generating a draft for approval...");
    for (let attempt = 0; attempt < 40; attempt++) {
      await new Promise(resolve => setTimeout(resolve, 3000));
      const dashboard = await api("/api/dashboard");
      state.dashboard = dashboard;
      const created = (dashboard.posts || []).find(post => !existingIds.has(post.id));
      if (created) {
        if (state.route === "posts") renderPosts();
        if (state.route === "calendar") await loadCalendarPosts();
        showToast("New draft is ready for approval on the Posts page.");
        return;
      }
    }
    showToast("Generation is still running. Refresh Posts to check its status.");
  } catch (error) { alert(error.message); }
}

function calendarRange() {
  const selected = state.selectedDate || dateKeyInTimezone(new Date());
  if (state.calendarView === "day") return [selected, selected];
  if (state.calendarView === "week") {
    const date = dateFromKey(selected);
    const sunday = shiftDateKey(selected, -date.getDay());
    return [sunday, shiftDateKey(sunday, 6)];
  }
  const month = state.calendarMonth || dateFromKey(selected);
  const first = new Date(month.getFullYear(), month.getMonth(), 1, 12);
  const start = shiftDateKey(
    `${first.getFullYear()}-${String(first.getMonth()+1).padStart(2,"0")}-01`,
    -first.getDay()
  );
  return [start, shiftDateKey(start, 41)];
}

async function loadCalendarPosts() {
  if (!state.authenticated) return;
  const request = ++state.calendarRequest;
  const [start, end] = calendarRange();
  state.calendarLoading = true;
  state.calendarError = "";
  renderCalendar();
  try {
    const result = await api(`/api/calendar/posts?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`);
    if (request !== state.calendarRequest || !state.authenticated) return;
    state.calendarTimeZone = result.timezone || "Asia/Kolkata";
    state.calendarPosts = result.posts || [];
  } catch (error) {
    if (request !== state.calendarRequest || !state.authenticated) return;
    state.calendarError = `Failed to load posts. ${error.message || ""}`.trim();
    state.calendarPosts = [];
  } finally {
    if (request === state.calendarRequest) {
      state.calendarLoading = false;
      if (state.authenticated && state.route === "calendar") renderCalendar();
    }
  }
}

function calendarDates() {
  const selected = state.selectedDate || dateKeyInTimezone(new Date());
  if (state.calendarView === "day") return [selected];
  if (state.calendarView === "week") {
    const sunday = shiftDateKey(selected, -dateFromKey(selected).getDay());
    return Array.from({length:7}, (_, index) => shiftDateKey(sunday, index));
  }
  const month = state.calendarMonth || dateFromKey(selected);
  const firstKey = `${month.getFullYear()}-${String(month.getMonth()+1).padStart(2,"0")}-01`;
  const start = shiftDateKey(firstKey, -dateFromKey(firstKey).getDay());
  return Array.from({length:42}, (_, index) => shiftDateKey(start, index));
}

function selectCalendarDate(key) {
  state.selectedDate = key;
  const selected = dateFromKey(key);
  if (state.calendarView === "month" &&
      (selected.getMonth() !== state.calendarMonth.getMonth() ||
       selected.getFullYear() !== state.calendarMonth.getFullYear())) {
    state.calendarMonth = new Date(selected.getFullYear(), selected.getMonth(), 1, 12);
    loadCalendarPosts();
    return;
  }
  renderCalendar();
}

function changeCalendarMonth(amount) {
  const base = state.calendarMonth || dateFromKey(state.selectedDate);
  state.calendarMonth = new Date(base.getFullYear(), base.getMonth()+amount, 1, 12);
  const selected = dateFromKey(state.selectedDate);
  if (selected.getFullYear() !== state.calendarMonth.getFullYear() ||
      selected.getMonth() !== state.calendarMonth.getMonth()) {
    state.selectedDate = `${state.calendarMonth.getFullYear()}-${String(state.calendarMonth.getMonth()+1).padStart(2,"0")}-01`;
  }
  loadCalendarPosts();
}

function setCalendarView(view) {
  if (!["month","week","day"].includes(view)) return;
  state.calendarView = view;
  loadCalendarPosts();
}

function calendarPostCard(post) {
  const caption = postCaption(post);
  const busy = state.calendarBusy.has(post.id);
  const scheduledTime = scheduledTimeLabel(post.scheduled_at);
  return `<article class="calendar-post-card">
    <div class="calendar-post-image">${post.image_url
      ? `<img src="${esc(post.image_url)}" alt="Scheduled post image" onerror="this.style.display='none';this.nextElementSibling.style.display='grid'"><div class="calendar-image-fallback" style="display:none">Image unavailable</div>`
      : `<div class="calendar-image-fallback">Image unavailable</div>`}</div>
    <div class="calendar-post-content">
      <div class="calendar-post-meta"><strong>${esc(scheduledTime || "Time unavailable")}</strong><span class="calendar-post-status ${esc(post.status)}">${esc(String(post.status || "scheduled").replaceAll("_"," "))}</span><span class="calendar-platforms" title="Instagram"><span aria-label="Instagram">◎</span></span></div>
      <strong>${esc(post.topic || "Untitled Post")}</strong>
      <p class="calendar-post-caption">${esc(caption || "Caption unavailable")}</p>
    </div>
    <div class="calendar-post-actions">
      <button class="schedule-action" ${busy?"disabled":""} onclick="schedulePost(${post.id})">${post.scheduled_at?"Change Schedule":"Schedule"}</button>
      <button class="publish-action" ${busy?"disabled":""} onclick="publishCalendarPost(${post.id})">Post Now</button>
      <button class="reject-action" ${busy?"disabled":""} onclick="rejectCalendarPost(${post.id})">Reject</button>
    </div>
  </article>`;
}

function renderCalendar() {
  const today = dateKeyInTimezone(new Date());
  const selected = state.selectedDate || today;
  const month = state.calendarMonth || dateFromKey(selected);
  const dates = calendarDates();
  const monthLabel = month.toLocaleDateString("en-US", {month:"long", year:"numeric"});
  const selectedPosts = state.calendarPosts.filter(post =>
    dateKeyInTimezone(post.scheduled_at) === selected
  );
  const datesHtml = dates.map(key => {
    const date = dateFromKey(key);
    const dayPosts = state.calendarPosts.filter(post => dateKeyInTimezone(post.scheduled_at) === key);
    const classes = [
      "calendar-day",
      date.getMonth() !== month.getMonth() || date.getFullYear() !== month.getFullYear() ? "outside" : "",
      key === today ? "today" : "",
      key === selected ? "selected" : "",
      dayPosts.length ? "has-posts" : ""
    ].filter(Boolean).join(" ");
    return `<button type="button" class="${classes}" aria-pressed="${key===selected}" onclick="selectCalendarDate('${key}')">
      <span class="calendar-day-number">${date.getDate()}</span>
      ${dayPosts.length ? `<span class="calendar-day-count">${dayPosts.length} ${dayPosts.length===1?"post":"posts"}</span>` : ""}
    </button>`;
  }).join("");
  const viewLabel = state.calendarView === "month" ? monthLabel :
    state.calendarView === "week" ? `${calendarDateLabel(calendarRange()[0], {month:"short",day:"numeric"})} – ${calendarDateLabel(calendarRange()[1], {month:"short",day:"numeric",year:"numeric"})}` :
    calendarDateLabel(selected);
  const postsContent = state.calendarLoading ? `<div class="calendar-posts-message">Loading posts...</div>` :
    state.calendarError ? `<div class="calendar-posts-message error">${esc(state.calendarError)}</div>` :
    selectedPosts.length ? selectedPosts.map(calendarPostCard).join("") :
    `<div class="calendar-posts-message">No posts scheduled for this date.</div>`;
  $("app-content").innerHTML = `<section class="calendar-page">
    ${pageHeader("Calendar","View and manage your scheduled Instagram posts",
      `<div class="calendar-view-controls">
        <button type="button" class="calendar-nav" aria-label="Previous ${state.calendarView}" onclick="navigateCalendar(-1)">‹</button>
        <b>${esc(viewLabel)}</b>
        <button type="button" class="calendar-nav" aria-label="Next ${state.calendarView}" onclick="navigateCalendar(1)">›</button>
        <div class="calendar-view-switch">${["month","week","day"].map(view=>`<button type="button" class="${state.calendarView===view?"active":""}" onclick="setCalendarView('${view}')">${view[0].toUpperCase()+view.slice(1)}</button>`).join("")}</div>
      </div>`)}
    <div class="calendar-layout">
      <section class="calendar-panel panel">
        <div class="calendar-month-heading"><span>${esc(monthLabel)}</span><button type="button" onclick="selectCalendarDate('${today}')">Today</button></div>
        ${state.calendarView !== "day" ? `<div class="calendar-weekdays"><span aria-label="Sunday"><b>Sunday</b><i>Sun</i></span><span aria-label="Monday"><b>Monday</b><i>Mon</i></span><span aria-label="Tuesday"><b>Tuesday</b><i>Tue</i></span><span aria-label="Wednesday"><b>Wednesday</b><i>Wed</i></span><span aria-label="Thursday"><b>Thursday</b><i>Thu</i></span><span aria-label="Friday"><b>Friday</b><i>Fri</i></span><span aria-label="Saturday"><b>Saturday</b><i>Sat</i></span></div>` : ""}
        <div class="calendar-dates ${state.calendarView}" style="--calendar-columns:${state.calendarView==="day"?1:7}">${datesHtml}</div>
      </section>
      <aside class="calendar-posts-panel panel">
        <h2>Posts for ${esc(calendarDateLabel(selected))}</h2>
        ${selectedPosts.length ? `<div class="calendar-post-count">${selectedPosts.length} ${selectedPosts.length===1?"Post":"Posts"}</div>` : ""}
        <div class="calendar-posts-scroll">${postsContent}</div>
      </aside>
    </div>
  </section>`;
}

function navigateCalendar(direction) {
  if (state.calendarView === "month") {
    changeCalendarMonth(direction);
    return;
  }
  const increment = state.calendarView === "week" ? 7 : 1;
  const next = shiftDateKey(state.selectedDate, direction * increment);
  state.selectedDate = next;
  const date = dateFromKey(next);
  state.calendarMonth = new Date(date.getFullYear(), date.getMonth(), 1, 12);
  loadCalendarPosts();
}

function openPostDetailByLocalId(postId) {
  const post = (state.dashboard?.posts || []).find(p=>p.id===postId);
  if (!post) return;
  if (post.status === "published" && post.instagram_id) openPostDetail(postId);
  else alert(`Post status: ${post.status}. Published insights are shown only after successful Instagram publishing.`);
}

function renderTrends() {
  const trends = state.dashboard?.trends || [];
  const refresh = state.dashboard?.trend_last_refresh;
  $("app-content").innerHTML = `${pageHeader("Trending Topics","Live topics discovered by the TrendPilot trend system",
    `<div class="trend-refresh"><small>${refresh?"Last refresh "+esc(dateLabel(refresh)+" "+timeLabel(refresh)):"Waiting for first refresh"}</small><button class="secondary" onclick="refreshTrends()">↻ Refresh</button></div>`)}<section class="panel trends-page"><div class="topic-table">${trends.length?trends.map((t,i)=>{
    let tags=[];
    try { tags=typeof t.hashtags==="string"?JSON.parse(t.hashtags||"[]"): (t.hashtags||[]); } catch {}
    const tagText=tags.slice(0,6).map(tag=>`#${esc(tag)}`).join(" ");
    return `<article><span>${i+1}</span><div><b>${esc(t.topic)}</b><small>${esc(t.source||"Trend source")} · ${esc(t.category||"Trending")}</small><small>${tagText||"Suggested hashtags unavailable"} · Discovered ${esc(t.discovered_at?dateLabel(t.discovered_at)+" "+timeLabel(t.discovered_at):"Recently")}</small></div><strong>${number(t.score)} popularity</strong></article>`;
  }).join(""):'<div class="empty-block">No trends discovered yet.</div>'}</div></section>`;
}

function renderAnalytics() {
  const posts = state.insights?.published_posts || [];
  $("app-content").innerHTML = `${pageHeader("Analytics","Publishing and Instagram performance analytics")}<section class="insights-cards">${insightCard("◉","Total Views",sumInsight(posts,"views"),null)}${insightCard("♥","Total Likes",sumPostMetric(posts,"likes"),null)}${insightCard("○","Total Comments",sumPostMetric(posts,"comments"),null)}${insightCard("◎","Reach",latestMetric(state.insights?.metrics?.reach),state.insights?.metrics?.reach)}</section><section class="panel performance-card"><div class="section-head"><h2>Publishing Performance</h2></div>${renderPostChart(posts)}</section>`;
}

function renderPosts() {
  const posts = state.dashboard?.posts || [];
  const selected = state.postsFilter==="all"?posts:posts.filter(p=>p.status===state.postsFilter);
  const filtered = selected.filter(p=>!state.search || `${p.topic||""} ${p.caption||""}`.toLowerCase().includes(state.search));
  $("app-content").innerHTML = `${pageHeader("Posts","Manage generated and published Instagram posts")}<section class="posts-page-toolbar"><div>${["all","pending_approval","approved","published","rejected"].map(s=>`<button class="${state.postsFilter===s?"active":""}" onclick="setPostsFilter('${s}')">${s==="all"?"All":s.replaceAll("_"," ")}</button>`).join("")}</div><input type="search" placeholder="Search posts..." oninput="state.search=this.value.toLowerCase();renderPosts()"></section><section class="posts-management-grid">${filtered.length?filtered.map(p=>{
    let actions = "";
    const busy = state.postsBusy.has(p.id);
    if (p.status==="pending_approval") actions=`<button class="approve-action" onclick="approveDraft(${p.id})">Approve &amp; Schedule</button><button class="reject-action" onclick="rejectPost(${p.id})">Reject</button>`;
    else if (p.status==="scheduled" || p.status==="approved") actions=`<button class="publish-action" ${busy?"disabled":""} onclick="publishLocalPost(${p.id})">Post Now</button><button class="reject-action" ${busy?"disabled":""} onclick="rejectPost(${p.id})">Reject</button>`;
    const image = p.image_url
      ? `<img src="${esc(p.image_url)}" alt="${esc(p.topic||"Instagram post")}" loading="lazy" decoding="async" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><div class="image-fallback" hidden>Image unavailable</div>`
      : `<div class="image-fallback">Image unavailable</div>`;
    const scheduledDate = p.scheduled_at
      ? `<small>Scheduled: ${scheduledDateLabel(p.scheduled_at)} ${scheduledTimeLabel(p.scheduled_at)}</small>`
      : "";
    const status = String(p.status || "unknown");
    const statusLabel = busy ? "Publishing" : status.replaceAll("_"," ").replace(/\b\w/g, letter => letter.toUpperCase());
    const statusClass = busy ? "publishing" : status.toLowerCase().replace(/[^a-z0-9_-]/g, "-");
    return `<article class="post-management-card">${image}<div class="post-management-body"><span class="post-status ${esc(statusClass)}">${esc(statusLabel)}</span><b>${esc(p.topic||"Untitled Post")}</b><small>Created ${dateLabel(p.created_at)}</small>${scheduledDate}<div class="post-actions">${actions}</div></div></article>`;
  }).join(""):'<div class="empty-block">No posts found.</div>'}</section>`;
}

function setPostsFilter(filter) { state.postsFilter = filter; renderPosts(); }

async function approveDraft(postId) {
  try {
    const result = await api(`/api/posts/${postId}/approve`, {method:"POST"});
    const post = (state.dashboard?.posts || []).find(item => item.id === postId);
    if (post) {
      post.status = result.status;
      post.scheduled_at = result.scheduled_at;
      post.recommended_at = result.scheduled_at;
      post.error = null;
    }
    renderPosts();
    state.dashboard = await api("/api/dashboard");
    renderPosts();
    showToast("Post approved and scheduled.");
  } catch (error) {
    const post = (state.dashboard?.posts || []).find(item => item.id === postId);
    if (post) post.error = error.message;
    renderPosts();
    alert(error.message);
  }
}

async function regenerateDraft(postId) {
  if (!confirm("Generate a new caption, hashtags, and image for this draft?")) return;
  try {
    await api(`/api/posts/${postId}/regenerate`, {method:"POST"});
    state.dashboard = await api("/api/dashboard");
    renderPosts();
    showToast("Draft content regenerated.");
  } catch (error) {
    alert(error.message);
    state.dashboard = await api("/api/dashboard");
    renderPosts();
  }
}

async function publishLocalPost(postId) {
  if (state.postsBusy.has(postId)) return;
  if (!confirm("Publish this post to Instagram now?")) return;
  state.postsBusy.add(postId);
  if (state.route === "posts") renderPosts();
  try {
    const result = await api(`/api/posts/${postId}/publish-now`, {method:"POST"});
    const post = (state.dashboard?.posts || []).find(item => item.id === postId);
    if (post) post.status = result.status;
    try {
      state.dashboard = await api("/api/dashboard");
    } catch (error) {
      if (state.route === "posts") renderPosts();
      alert(`Post published, but its status could not be refreshed: ${error.message}`);
      return;
    }
    if (state.route === "calendar") await loadCalendarPosts();
    else if (state.route === "posts") renderPosts();
    showToast("Post published successfully.");
  } catch (error) {
    try {
      state.dashboard = await api("/api/dashboard");
      if (state.route === "posts") renderPosts();
    } catch (refreshError) {
      alert(`${error.message}\n\nCould not refresh post status: ${refreshError.message}`);
      return;
    }
    alert(error.message);
  } finally {
    state.postsBusy.delete(postId);
    if (state.route === "posts") renderPosts();
  }
}

async function schedulePost(postId) {
  const actionRoute = state.route;
  const post = [...(state.calendarPosts || []), ...(state.dashboard?.posts || [])]
    .find(p => p.id === postId);
  if (!post) return;
  const value = post.scheduled_at || post.recommended_at;
  let defaultValue = "";
  if (value) {
    const date = new Date(value);
    if (!Number.isNaN(date.getTime())) {
      const parts = new Intl.DateTimeFormat("en-CA", {
        timeZone:"Asia/Kolkata", year:"numeric", month:"2-digit",
        day:"2-digit", hour:"2-digit", minute:"2-digit", hourCycle:"h23"
      }).formatToParts(date);
      const fields = Object.fromEntries(parts.map(part => [part.type, part.value]));
      defaultValue = `${fields.year}-${fields.month}-${fields.day}T${fields.hour}:${fields.minute}`;
    }
  }
  const selected = prompt("Choose a date and time in India Standard Time (YYYY-MM-DDTHH:MM):", defaultValue);
  if (!selected) return;
  state.calendarBusy.add(postId);
  if (state.route === "calendar") renderCalendar();
  try {
    await api(`/api/posts/${postId}/reschedule`, {
      method:"POST",
      body:JSON.stringify({scheduled_at:selected})
    });
    state.dashboard = await api("/api/dashboard");
    showToast("Post scheduled successfully.");
    if (state.route === "calendar") await loadCalendarPosts();
    else if (state.route === "posts") renderPosts();
  } catch (error) {
    alert(error.message);
  } finally {
    state.calendarBusy.delete(postId);
    if (actionRoute === "calendar" && state.route === "calendar") renderCalendar();
  }
}

async function rejectPost(postId) {
  if (!confirm("Are you sure you want to reject this post?")) return;
  try {
    await api(`/api/posts/${postId}/reject`, {method:"POST"});
    state.dashboard = await api("/api/dashboard");
    if (state.route === "calendar") await loadCalendarPosts();
    else if (state.route === "posts") renderPosts();
    showToast("Post rejected.");
  } catch (error) {
    alert(error.message);
  }
}

async function publishCalendarPost(postId) {
  if (!confirm("Publish this post to Instagram now?")) return;
  state.calendarBusy.add(postId);
  renderCalendar();
  try {
    await api(`/api/posts/${postId}/publish-now`, {method:"POST"});
    state.dashboard = await api("/api/dashboard");
    showToast("Post published successfully.");
    await loadCalendarPosts();
  } catch (error) {
    alert(error.message);
  } finally {
    state.calendarBusy.delete(postId);
    if (state.route === "calendar") renderCalendar();
  }
}

async function rejectCalendarPost(postId) {
  if (!confirm("Are you sure you want to reject this post?")) return;
  state.calendarBusy.add(postId);
  renderCalendar();
  try {
    await api(`/api/posts/${postId}/reject`, {method:"POST"});
    state.dashboard = await api("/api/dashboard");
    showToast("Post rejected.");
    await loadCalendarPosts();
  } catch (error) {
    alert(error.message);
  } finally {
    state.calendarBusy.delete(postId);
    if (state.route === "calendar") renderCalendar();
  }
}

async function refreshTrends() {
  try {
    await api("/api/trends/refresh", {method:"POST"});
    await loadDashboard();
    if (state.route === "trends") renderTrends();
  } catch (error) {
    alert(error.message);
  }
}

function searchEverything(value) {
  state.search = value.trim().toLowerCase();
  if (state.route === "posts") renderPosts();
}

function navigate(route) {
  location.hash = `#${route}`;
}

async function renderRoute() {
  if (!state.authenticated) return;
  state.route = location.hash.replace("#","") || "dashboard";
  if (!["dashboard","calendar","trends","analytics","insights","posts"].includes(state.route)) state.route = "dashboard";
  document.body.classList.toggle("calendar-route", state.route === "calendar");
  document.querySelectorAll(".sidebar nav a").forEach(link => link.classList.toggle("active", link.dataset.route === state.route));
  if (state.route === "dashboard") renderDashboard();
  if (state.route === "insights") renderInsights();
  if (state.route === "calendar") {
    if (!state.selectedDate) state.selectedDate = dateKeyInTimezone(new Date());
    if (!state.calendarMonth) {
      const current = dateFromKey(state.selectedDate);
      state.calendarMonth = new Date(current.getFullYear(), current.getMonth(), 1, 12);
    }
    loadCalendarPosts();
  }
  if (state.route === "trends") renderTrends();
  if (state.route === "analytics") renderAnalytics();
  if (state.route === "posts") renderPosts();
  window.scrollTo({top:0,behavior:"smooth"});
}

window.addEventListener("hashchange", renderRoute);
window.addEventListener("load", async () => {
  $("instagram-login-button").addEventListener("click", () => {
    window.location.assign("/auth/instagram");
  });
  $("logout-button").addEventListener("click", logout);
  if (!await initializeAuth()) return;
  if (!location.hash) location.hash = "#dashboard";
  try {
    await loadDashboard();
  } catch (error) {
    if (state.authenticated) console.error(error);
  }
  await renderRoute();
});

setInterval(async () => {
  if (!state.authenticated) return;
  try {
    await loadDashboard();
    if (state.route === "trends") renderTrends();
    if (state.route === "dashboard") renderDashboard();
  } catch (error) {
    console.error("Automatic TrendPilot refresh failed:", error);
  }
}, 10 * 60 * 1000);
