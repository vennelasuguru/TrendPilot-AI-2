const state = {
  dashboard: null, insights: null, insightsDays: 30, route: "dashboard",
  suggestedPosts: [], suggestionsGeneration: null, suggestionsLoading: false,
  suggestionsError: "", suggestionsFilter: "active", suggestionsBusy: new Set(),
  suggestionsRequest: false, suggestionsRetrying: false,
  postsFilter: "all", search: "", calendarMonth: null, selectedDate: null,
  calendarView: "month", calendarPosts: [], calendarTimeZone: "Asia/Kolkata", calendarLoading: false,
  calendarError: "", calendarRequest: 0, calendarBusy: new Set(), postsBusy: new Set(),
  authenticated: false, csrfToken: "", account: null, insightsLoading: false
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
window.toggleLoginInstructions = function () {
    const content = document.getElementById("loginInstructions");
    const dropdown = document.querySelector(".login-help-dropdown");

    if (!content || !dropdown) {
        console.error("Login instructions panel not found");
        return;
    }

    content.hidden = !content.hidden;

    dropdown.classList.toggle("active", !content.hidden);
};
function showLogin(message = "") {
  state.authenticated = false;
  state.csrfToken = "";
  state.account = null;
  state.dashboard = null;
  state.insights = null;
  state.suggestedPosts = [];
  state.suggestionsGeneration = null;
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
  if (value === null || value === undefined) return "Data unavailable";
  const n = Number(value);
  if (!Number.isFinite(n)) return "Data unavailable";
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
  return `<span class="unavailable" title="${esc(reason || "Not provided by Instagram")}">Data unavailable</span>`;
}

function latestMetric(series) {
  if (!Array.isArray(series) || !series.length) return null;
  const value = series[series.length - 1].value;
  return value === null || value === undefined ? null : Number(value);
}

function sumPostMetric(posts, key) {
  if (!posts.length) return null;
  let sum = 0;
  for (const post of posts) {
    const value = post[key];
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return null;
    sum += Number(value);
  }
  return sum;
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
  const dateKeys = [...new Set(keys.flatMap(key => (seriesMap[key] || []).map(point => point.date).filter(Boolean)))].sort();
  const all = keys.flatMap(key => (seriesMap[key] || []).map(p => Number(p.value)).filter(Number.isFinite));
  if (!all.length) return `<div class="chart-empty">No Instagram metric history is available for this period.</div>`;
  const max = Math.max(...all, 1);
  const width = 720, height = 220, left = 48, top = 12, right = 10, bottom = 30;
  const colors = {views:"#4f72e8", likes:"#ec4d84", comments:"#20ad74", reach:"#7551df"};
  const dateNumbers = dateKeys.map(key => Date.parse(`${key}T00:00:00Z`)).filter(Number.isFinite);
  const minDate = Math.min(...dateNumbers);
  const maxDate = Math.max(...dateNumbers);
  let grid = "";
  for (let i = 0; i <= 4; i++) {
    const y = top + (height - top - bottom) * i / 4;
    grid += `<line x1="${left}" y1="${y}" x2="${width-right}" y2="${y}" stroke="#ececf4"/><text x="5" y="${y+4}" fill="#8b8da2" font-size="10">${number(Math.round(max*(4-i)/4))}</text>`;
  }
  let paths = "";
  const xForDate = (date, index) => {
    const timestamp = Date.parse(`${date}T00:00:00Z`);
    if (dateNumbers.length && Number.isFinite(timestamp)) {
      if (maxDate === minDate) return left + (width-left-right) / 2;
      return left + (timestamp-minDate) / (maxDate-minDate) * (width-left-right);
    }
    return left + index * ((width-left-right) / Math.max(dateKeys.length-1,1));
  };
  keys.forEach(key => {
    let segment = [];
    const appendSegment = () => {
      if (segment.length > 1) {
        paths += `<polyline points="${segment.join(" ")}" fill="none" stroke="${colors[key]}" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>`;
      } else if (segment.length === 1) {
        const [x,y] = segment[0].split(",");
        paths += `<circle cx="${x}" cy="${y}" r="3" fill="${colors[key]}"/>`;
      }
      segment = [];
    };
    (seriesMap[key] || []).forEach((point,index) => {
      if (point.value === null || point.value === undefined || !Number.isFinite(Number(point.value))) {
        appendSegment();
        return;
      }
      const x = xForDate(point.date, index);
      const y = top + (height-top-bottom) * (1 - Number(point.value)/max);
      segment.push(`${x.toFixed(1)},${y.toFixed(1)}`);
    });
    appendSegment();
  });
  let labels = "";
  if (dateKeys.length) {
    const labelCount = Math.min(5, dateKeys.length);
    const indexes = Array.from({length:labelCount}, (_,i) => Math.round(i * (dateKeys.length - 1) / Math.max(labelCount - 1,1)));
    indexes.forEach(index => {
      const key = dateKeys[index];
      const x = xForDate(key, index);
      const date = new Date(`${key}T12:00:00`);
      const label = Number.isNaN(date.getTime()) ? key : date.toLocaleDateString("en-IN", {day:"numeric",month:"short"});
      labels += `<text x="${x}" y="${height-5}" text-anchor="middle" fill="#8b8da2" font-size="10">${esc(label)}</text>`;
    });
  }
  return `<svg class="line-chart" viewBox="0 0 ${width} ${height}" role="img" aria-label="Instagram post views, likes and comments by publish date">${grid}${paths}${labels}</svg>`;
}

function setConnection(data) {
  const label = $("connection-label");
  if (!label) return;
  const account = data?.account?.username;
  label.textContent = data?.connected ? (account ? `@${account} Connected` : "Instagram Connected") : "Instagram Not Connected";
  label.previousElementSibling?.classList.toggle("offline", !data?.connected);
}

async function loadInsights(forceRefresh = false) {
  if (!state.authenticated) return;
  state.insightsLoading = true;
  if (state.route === "insights") renderInsights();
  try {
    const insights = await api(`/api/instagram/insights?days=${state.insightsDays}&refresh=${forceRefresh}`);
    if (!state.authenticated) return;
    state.insights = insights;
    setConnection(state.insights);
  } catch (error) {
    if (!state.authenticated) return;
    state.insights = {connected:false, reason:error.message, account:null, metrics:{}, published_posts:[], unavailable:[{metric:"account",reason:error.message}]};
    setConnection(state.insights);
  } finally {
    state.insightsLoading = false;
    if (state.authenticated && state.route === "insights") renderInsights();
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
  if (state.route === "insights") renderInsights();
  if (state.route === "analytics") renderAnalytics();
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
   
    ["◷","Scheduled Posts",counts.scheduled ?? 0,null,"blue"],
    ["◆","Published Posts",counts.published ?? 0,null,"green"],
    ["×","Rejected Posts",counts.rejected ?? 0,null,"Red"],
  ];
  return cards.map(([icon,title,value,note,color]) => `<article class="summary-card ${color}"><div class="summary-icon">${icon}</div><div><b>${value === null ? metricUnavailable("Unavailable in Instagram response") : number(value)}</b><small>${title}</small></div><div class="summary-trend">${sparkline(value === null ? [] : [value])}</div></article>`).join("");
}

function renderDashboard() {
  const posts = state.insights?.published_posts || [];
  const metrics = state.insights?.metrics || {};
  const likes = displayedPostMetric(state.insights, "likes");
  const comments = displayedPostMetric(state.insights, "comments");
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
  const engagementRate = latestMetric(metrics.engagement_rate);
  const engagementReason = unavailableReason(state.insights, "engagement_rate");
  $("app-content").innerHTML = `
    ${pageHeader("Welcome back, Vennela Sagar!", "Here's your Instagram performance overview",
      `<button class="primary" onclick="runExtraPost()">✦ Generate Extra Post</button><button class="secondary" onclick="navigate('calendar')">View Calendar &nbsp;→</button>`)}
    ${state.insights?.stale ? `<div class="api-warning"><b>Showing cached Instagram data</b><p>${esc(state.insights.stale_reason || "The latest metrics could not be refreshed.")}</p></div>` : ""}
    <section class="summary-grid">
      <article class="summary-card purple"><div class="summary-icon">✦</div><div><b>${todayGenerated} / ${target}</b><small>Today&apos;s Generation</small></div></article>
      <article class="summary-card green"><div class="summary-icon">◷</div><div><b>${counts.pending_approval || 0}</b><small>Pending Approval</small></div></article>
      ${dashboardSummaryCards(posts, metrics)}
      <article class="summary-card blue"><div class="summary-icon">↻</div><div><b>${trendRefresh ? dateLabel(trendRefresh) : "Starting"}</b><small>Trend Refresh</small></div></article>
      <article class="summary-card engagement"><div class="summary-icon">♛</div><div><b>${engagementRate === null ? metricUnavailable(engagementReason) : `${engagementRate.toFixed(2)}%`}</b><small>Engagement Rate</small></div><div class="summary-trend">${engagementRate === null ? sparkline([]) : sparkline([engagementRate])}</div></article>
    </section>
    <section class="dashboard-grid">
      <article class="panel performance-card">
        <div class="section-head"><div><h2>Performance Overview</h2><small>Published Instagram post performance</small></div><select class="period-select" onchange="changeInsightsDays(this.value)"><option value="7" ${state.insightsDays===7?"selected":""}>Last 7 Days</option><option value="30" ${state.insightsDays===30?"selected":""}>Last 30 Days</option><option value="90" ${state.insightsDays===90?"selected":""}>Last 90 Days</option></select></div>
        <div class="chart-legend"><span class="views">● Views</span><span class="likes">● Likes</span><span class="comments">● Comments</span></div>
        ${renderPostChart(state.insights?.performance || [], state.insightsLoading)}
      </article>
      ${top ? renderTopPost(top) : `<article class="panel top-post-empty"><div class="section-head"><h2>Top Performing Post</h2></div><div class="empty-block">${state.insightsLoading ? "Loading recent Instagram posts…" : "No successfully published Instagram posts are available."}</div></article>`}
      <article class="panel insights-summary">
        <div class="section-head"><div><h2>Instagram Insights</h2></div><button class="link-btn" onclick="navigate('insights')">View Detailed Insights →</button></div>
        <div class="instagram-stat-grid">
          ${instagramStat("◉","Accounts Reached",latestMetric(metrics.reach),unavailableReason(state.insights,"reach"))}
          ${instagramStat("◎","Views",latestMetric(metrics.views),unavailableReason(state.insights,"views"))}
          ${instagramStat("♥",likes.label,likes.value,likes.reason)}
          ${instagramStat("○",comments.label,comments.value,comments.reason)}
          ${instagramStat("♙","Total Followers",state.insights?.account?.followers_count ?? null,unavailableReason(state.insights,"total_followers"))}
          ${instagramStat("↗","Follower Growth",latestMetric(metrics.follower_growth),unavailableReason(state.insights,"follower_growth"))}
        </div>
      </article>
      <article class="panel recent-posts">
        <div class="section-head"><div><h2>Recent Posts</h2></div><button class="link-btn" onclick="navigate('posts')">View All →</button></div>
        <div class="recent-grid">${recent.length ? recent.map((post,index)=>postCardMini(post,index)).join("") : `<div class="empty-block">${state.insightsLoading ? "Loading recent Instagram posts…" : "No published Instagram posts found."}</div>`}</div>
      </article>
    </section>
    <section class="panel trending-today"><div class="section-head"><div><h2>Trending Topics Today</h2></div><button class="link-btn" onclick="navigate('trends')">View More →</button></div><div class="topic-pills">${trends.slice(0,8).map(t=>`<button onclick="navigate('trends')">${esc(t.display_title||t.topic)}</button>`).join("") || '<span class="empty-inline">No trending topics discovered yet.</span>'}</div></section>`;
}

function unavailableReason(data, metric) {
  return (data?.unavailable || []).find(item => item.metric === metric)?.reason || "Instagram did not return this metric.";
}

function displayedPostMetric(data, metric) {
  const accountValue = latestMetric(data?.metrics?.[metric]);
  return {
    label:metric[0].toUpperCase()+metric.slice(1),
    value:accountValue,
    reason:unavailableReason(data, metric)
  };
}

function instagramStat(icon, label, value, reason) {
  return `<div class="instagram-stat"><span>${icon}</span><div><b>${value === null || value === undefined ? metricUnavailable(reason) : number(value)}</b><small>${label}</small></div></div>`;
}

function renderPostChart(performance, loading = false) {
  if (loading && !performance.length) return `<div class="chart-empty">Loading Instagram performance…</div>`;
  if (!performance.length) return `<div class="chart-empty">No published Instagram posts are available for charting in this period.</div>`;
  const data = {
    views: performance.map(point=>({date:point.date,value:point.views})),
    likes: performance.map(point=>({date:point.date,value:point.likes})),
    comments: performance.map(point=>({date:point.date,value:point.comments}))
  };
  return lineChart(data);
}

function renderTopPost(post) {
  return `<article class="panel top-post"><div class="section-head"><div><h2>Top Performing Post</h2></div><span class="top-badge">🔥 Top Post</span></div>
    <div class="top-post-body">${post.image_url ? `<img src="${esc(post.image_url)}" alt="${esc(post.caption || "Instagram post")}">` : `<div class="image-fallback">Image unavailable</div>`}<div class="top-post-info"><b>${esc(post.caption || "Caption unavailable")}</b><small>${dateLabel(post.published_at)}</small><div class="post-metrics"><span>◉ ${number(post.insights?.views)}</span><span>♥ ${number(post.likes)}</span><span>○ ${number(post.comments)}</span></div></div></div></article>`;
}

function postCardMini(post, index) {
  return `<button class="recent-post" onclick="openInsightPost(${index})">${post.image_url ? `<img src="${esc(post.image_url)}" alt="${esc(post.caption || "Instagram post")}">` : `<span class="image-fallback">No image</span>`}<span><b>${esc(post.caption || "Caption unavailable")}</b><small>${esc(dateLabel(post.published_at))}</small><small>♥ ${number(post.likes)} · ○ ${number(post.comments)} · ◉ ${number(post.insights?.views)}</small></span></button>`;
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
  const likes = displayedPostMetric(data, "likes");
  const comments = displayedPostMetric(data, "comments");
  const unavailableReasons = (data.unavailable || []).map(x=>`<li><b>${esc(x.metric)}</b>: ${esc(x.reason)}</li>`).join("");
  if (state.insightsLoading && !state.insights) {
    $("app-content").innerHTML = `${pageHeader("Instagram Insights","Loading account and post performance…")}<div class="chart-empty" role="status">Loading Instagram Insights…</div>`;
    return;
  }
  $("app-content").innerHTML = `
    ${pageHeader("Instagram Insights", data.connected ? `Last refreshed ${dateLabel(data.refreshed_at)} · ${timeLabel(data.refreshed_at)}` : "Instagram connection unavailable",
      `<div class="insight-controls"><select onchange="changeInsightsDays(this.value)"><option value="7" ${state.insightsDays===7?"selected":""}>Last 7 Days</option><option value="30" ${state.insightsDays===30?"selected":""}>Last 30 Days</option><option value="90" ${state.insightsDays===90?"selected":""}>Last 90 Days</option></select><button class="secondary" onclick="refreshInsights()">↻ Refresh Insights</button></div>`)}
    ${data.connected ? "" : `<div class="api-warning"><b>Instagram metrics unavailable</b><p>${esc(data.reason || "Reconnect Instagram and verify that the account has granted the required insights permissions.")}</p></div>`}
    ${data.stale ? `<div class="api-warning"><b>Showing cached Instagram data</b><p>${esc(data.stale_reason || "The latest metrics could not be refreshed.")}</p></div>` : ""}
    ${unavailableReasons ? `<details class="permission-details"><summary>Permission or API availability details</summary><ul>${unavailableReasons}</ul></details>` : ""}
    &#x20;\<section class="insights-cards" style="display\:grid;grid-template-columns\:repeat(4,minmax(0,1fr));gap:13px;margin:16px 0;">

&#x20; \<div style="background\:linear-gradient(135deg,rgba(204,119,164,0.88),rgba(226,165,194,0.78));backdrop-filter\:blur(14px);-webkit-backdrop-filter\:blur(14px);border:1px solid rgba(255,255,255,0.55);border-radius:17px;padding:12px 15px;min-height:88px;box-shadow:0 5px 16px rgba(155,83,125,0.18),inset 0 1px 2px rgba(255,255,255,0.5);color:#fff;">
&#x20;   \<div style="font-size:21px;margin-bottom:3px;">◉\</div>
&#x20;   \<div style="font-size:29px;font-weight:800;line-height:1.15;">${latestMetric(metrics.views)}\</div>
&#x20;   \<div style="font-size:15px;font-weight:700;margin-top:3px;">Views\</div>
&#x20; \</div>

&#x20; \<div style="background\:linear-gradient(135deg,rgba(99,139,190,0.88),rgba(151,185,222,0.78));backdrop-filter\:blur(14px);-webkit-backdrop-filter\:blur(14px);border:1px solid rgba(255,255,255,0.55);border-radius:17px;padding:12px 15px;min-height:88px;box-shadow:0 5px 16px rgba(75,112,160,0.18),inset 0 1px 2px rgba(255,255,255,0.5);color:#fff;">     \<div style="font-size:21px;margin-bottom:3px;">◎\</div>     \<div style="font-size:29px;font-weight:800;line-height:1.15;">${latestMetric(metrics.reach)}\</div>     \<div style="font-size:15px;font-weight:700;margin-top:3px;">Accounts Reached\</div>   \</div>

&#x20; \<div style="background\:linear-gradient(135deg,rgba(196,133,83,0.88),rgba(229,181,139,0.8));backdrop-filter\:blur(14px);-webkit-backdrop-filter\:blur(14px);border:1px solid rgba(255,255,255,0.55);border-radius:17px;padding:12px 15px;min-height:88px;box-shadow:0 5px 16px rgba(160,105,60,0.18),inset 0 1px 2px rgba(255,255,255,0.5);color:#fff;">     \<div style="font-size:21px;margin-bottom:3px;">♥\</div>     \<div style="font-size:29px;font-weight:800;line-height:1.15;">${likes.value}\</div>     \<div style="font-size:15px;font-weight:700;margin-top:3px;">${likes.label}\</div>   \</div>

&#x20; \<div style="background\:linear-gradient(135deg,rgba(91,145,116,0.88),rgba(150,193,164,0.8));backdrop-filter\:blur(14px);-webkit-backdrop-filter\:blur(14px);border:1px solid rgba(255,255,255,0.55);border-radius:17px;padding:12px 15px;min-height:88px;box-shadow:0 5px 16px rgba(65,120,88,0.18),inset 0 1px 2px rgba(255,255,255,0.5);color:#fff;">     \<div style="font-size:21px;margin-bottom:3px;">○\</div>     \<div style="font-size:29px;font-weight:800;line-height:1.15;">${comments.value}\</div>     \<div style="font-size:15px;font-weight:700;margin-top:3px;">${comments.label}\</div>   \</div>

\</section>

    <section class="insights-grid">
      <article class="panel performance-card"><div class="section-head"><h2>Performance Overview</h2></div><div class="chart-legend"><span class="views">● Views</span><span class="likes">● Likes</span><span class="comments">● Comments</span></div>${renderPostChart(data.performance || [], state.insightsLoading)}</article>
      <article class="panel engagement-card"><div class="section-head"><h2>Engagement</h2></div><div class="engagement-metrics">
        ${engagementMini("Engagement Rate",latestMetric(metrics.engagement_rate),unavailableReason(data,"engagement_rate"),"percent")}
        ${engagementMini("Total Followers",data.account?.followers_count ?? null,unavailableReason(data,"total_followers"))}
        ${engagementMini("Profile Visits",latestMetric(metrics.profile_views),unavailableReason(data,"profile_views"))}
        ${engagementMini("Website Clicks",latestMetric(metrics.website_clicks),unavailableReason(data,"website_clicks"))}
        ${engagementMini("Shares",latestMetric(metrics.shares),unavailableReason(data,"shares"))}
        ${engagementMini("Saves",latestMetric(metrics.saves),unavailableReason(data,"saves"))}
        ${engagementMini("Accounts Engaged",latestMetric(metrics.accounts_engaged),unavailableReason(data,"accounts_engaged"))}
      </div></article>
    </section>
    <section class="panel post-performance"><div class="section-head"><div><h2>Post Performance</h2><small>Recently published Instagram posts</small></div></div><div class="published-grid">${posts.length ? posts.map((post,index)=>postPerformanceCard(post,index)).join("") : `<div class="empty-block">No published Instagram posts are available.</div>`}</div></section>`;
}

function insightCard(icon,title,value,series,reason,metricColor) {
  const unavailable = value === null;
  return `<article class="insight-card ${metricColor ? `insight-card-${metricColor}` : ""}"><span class="insight-icon">${icon}</span><div><b>${unavailable ? metricUnavailable(reason) : number(value)}</b><small>${title}</small></div><div class="summary-trend">${unavailable ? "" : sparkline((series||[]).map(p=>p.value))}</div></article>`;
}

function engagementMini(label, value, reason, format = "number") {
  const rendered = typeof value !== "number"
    ? metricUnavailable(reason)
    : format === "percent" ? `${value.toFixed(2)}%` : number(value);
  const notes = [];
  if (format === "percent") notes.push("Formula: total interactions ÷ accounts reached × 100.");
  if (typeof value !== "number") notes.push(reason || "Instagram did not return this metric.");
  return `<div><small>${label}</small><b>${rendered}</b>${notes.map(note=>`<p>${esc(note)}</p>`).join("")}</div>`;
}

function postPerformanceCard(post,index) {
  return `<article class="published-card"><div class="published-image">${post.image_url ? `<img src="${esc(post.image_url)}" alt="${esc(post.caption || "Instagram post")}">` : `<div class="image-fallback">Image unavailable</div>`}<span class="published-status">Published</span></div><div class="published-body"><b>${esc(post.caption || "Caption unavailable")}</b><small>${dateLabel(post.published_at)} · ${timeLabel(post.published_at)}</small><div class="published-metrics">
    <span>◉ <b>${number(post.insights?.views)}</b><small>Views</small></span><span>♥ <b>${number(post.likes)}</b><small>Likes</small></span><span>○ <b>${number(post.comments)}</b><small>Comments</small></span><span>◎ <b>${number(post.insights?.reach)}</b><small>Reach</small></span>
  </div><button onclick="openInsightPost(${index})">View Details →</button></div></article>`;
}

function openInsightPost(index) {
  const post = state.insights?.published_posts?.[index];
  if (!post) return;
  const modal = document.createElement("div");
  modal.className = "detail-modal";
  modal.innerHTML = `<div class="detail-backdrop" onclick="this.parentElement.remove()"></div><article class="detail-dialog"><button class="detail-close" onclick="this.closest('.detail-modal').remove()">×</button><div class="detail-dialog-grid">${post.image_url ? `<img src="${esc(post.image_url)}" alt="${esc(post.caption || "Instagram post")}">` : `<div class="image-fallback">Image unavailable</div>`}<div><small class="dialog-label">Instagram post details</small><h2>${esc(post.caption || "Caption unavailable")}</h2><div class="dialog-metrics">
      <span><b>${number(post.insights?.views)}</b><small>Views</small></span><span><b>${number(post.likes)}</b><small>Likes</small></span><span><b>${number(post.comments)}</b><small>Comments</small></span><span><b>${number(post.insights?.reach)}</b><small>Reach</small></span><span><b>${number(post.insights?.shares)}</b><small>Shares</small></span><span><b>${number(post.insights?.saved)}</b><small>Saves</small></span>
    </div><div class="detail-date">Published ${dateLabel(post.published_at)} ${timeLabel(post.published_at)}</div>${post.permalink ? `<a class="dialog-link" href="${esc(post.permalink)}" target="_blank" rel="noopener">Open on Instagram ↗</a>` : ""}</div></div></article>`;
  document.body.appendChild(modal);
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
  await loadInsights(true);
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

async function loadCalendarPosts(suppressRefreshError = false) {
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
    if (suppressRefreshError) {
      console.error("Calendar refresh failed after a completed action.", error);
      state.calendarError = "";
    } else {
      state.calendarError = `Failed to load posts. ${error.message || ""}`.trim();
    }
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
      <div class="calendar-post-meta"><strong>${esc(scheduledTime || "Time unavailable")}</strong><span class="calendar-post-status ${esc(post.status)}">${esc(post.status === "failed" ? "Failed" : String(post.status || "scheduled").replaceAll("_"," "))}</span><span class="calendar-platforms" title="Instagram"><span aria-label="Instagram">◎</span></span></div>
      <strong>${esc(post.topic || "Untitled Post")}</strong>
      <p class="calendar-post-caption">${esc(caption || "Caption unavailable")}</p>
      ${post.status === "failed" && post.error ? `<small class="post-management-error">${esc(post.error)}</small>` : ""}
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
    const title=esc(t.display_title||t.topic);
    const popularity=t.popularity!==null&&t.popularity!==undefined?`Approx. search volume ${number(t.popularity)} (Google Trends)`:"Popularity not reported by source";
    return `<article><span>${i+1}</span><div><b title="Original headline: ${esc(t.topic)}">${title}</b><small>${esc(t.source||"Trend source")} · ${esc(t.category||"Trending")}</small><small>${tagText||"Suggested hashtags unavailable"} · Discovered ${esc(t.discovered_at?dateLabel(t.discovered_at)+" "+timeLabel(t.discovered_at):"Recently")}</small></div><strong>${popularity}</strong></article>`;
  }).join(""):'<div class="empty-block">No trends discovered yet.</div>'}</div></section>`;
}

function renderAnalytics() {
  const metrics = state.insights?.metrics || {};
  const data = state.insights || {};
  const likes = displayedPostMetric(data, "likes");
  const comments = displayedPostMetric(data, "comments");
  $("app-content").innerHTML = `${pageHeader("Analytics","Publishing and Instagram performance analytics")}<section class="insights-cards">${insightCard("◉","Views",latestMetric(metrics.views),metrics.views,unavailableReason(data,"views"),"views")}${insightCard("♥",likes.label,likes.value,metrics.likes,likes.reason,"likes")}${insightCard("○",comments.label,comments.value,metrics.comments,comments.reason,"comments")}${insightCard("◎","Accounts Reached",latestMetric(metrics.reach),metrics.reach,unavailableReason(data,"reach"),"reach")}</section><section class="panel performance-card"><div class="section-head"><h2>Publishing Performance</h2></div>${renderPostChart(data.performance || [], state.insightsLoading)}</section>`;
}

function renderPosts() {
  const posts = state.dashboard?.posts || [];
  const selected = state.postsFilter==="all"
    ? posts
    : posts.filter(p=>p.status===state.postsFilter);
  const filtered = selected.filter(p=>!state.search || `${p.topic||""} ${p.caption||""}`.toLowerCase().includes(state.search));
  const filters = ["all","pending_approval","scheduled","published","rejected"];
  const filterLabels = {
    all:"All", pending_approval:"Pending Approval",
    scheduled:"Scheduled", published:"Published", rejected:"Rejected"
  };
  $("app-content").innerHTML = `${pageHeader("Posts","Manage generated and published Instagram posts")}<section class="posts-page-toolbar"><div>${filters.map(s=>`<button class="${state.postsFilter===s?"active":""}" onclick="setPostsFilter('${s}')">${filterLabels[s]}</button>`).join("")}</div><input type="search" placeholder="Search posts..." oninput="state.search=this.value.toLowerCase();renderPosts()"></section><section class="posts-management-grid">${filtered.length?filtered.map(p=>{
    let actions = "";
    const busy = state.postsBusy.has(p.id);
    if (p.status==="pending_approval") actions=`<button class="approve-action" onclick="approveDraft(${p.id})">Approve &amp; Schedule</button><button class="reject-action" onclick="rejectPost(${p.id})">Reject</button>`;
    else if (p.status==="scheduled" || p.status==="approved" || p.status==="failed") actions=`<button class="publish-action" ${busy?"disabled":""} onclick="publishLocalPost(${p.id})">Post Now</button><button class="reject-action" ${busy?"disabled":""} onclick="rejectPost(${p.id})">Reject</button>`;
    else if (p.status==="published" && p.instagram_id) actions=`<button class="delete-instagram-action" ${busy?"disabled":""} onclick="deleteInstagramPost(${p.id})">Delete</button>`;
    const image = p.image_url
      ? `<img src="${esc(p.image_url)}" alt="${esc(p.topic||"Instagram post")}" loading="lazy" decoding="async" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><div class="image-fallback" hidden>Image unavailable</div>`
      : `<div class="image-fallback">Image unavailable</div>`;
    const scheduledDate = p.scheduled_at
      ? `<small>Scheduled: ${scheduledDateLabel(p.scheduled_at)} ${scheduledTimeLabel(p.scheduled_at)}</small>`
      : "";
    const status = String(p.status || "unknown");
    const showStatusBadge = !busy && !["approved","publishing","failed"].includes(status);
    const statusBadge = showStatusBadge
      ? `<span class="post-status ${esc(status.toLowerCase().replace(/[^a-z0-9_-]/g, "-"))}">${esc(status.replaceAll("_"," ").replace(/\b\w/g, letter => letter.toUpperCase()))}</span>`
      : "";
    return `<article class="post-management-card">${image}<div class="post-management-body">${statusBadge}<b>${esc(p.topic||"Untitled Post")}</b><small>Created ${dateLabel(p.created_at)}</small>${scheduledDate}<div class="post-actions">${actions}</div></div></article>`;
  }).join(""):'<div class="empty-block">No posts found.</div>'}</section>`;
}

async function loadSuggestedPosts(silent = false) {
  if (!state.authenticated || state.suggestionsRequest) return;
  state.suggestionsRequest = true;
  if (!silent) {
    state.suggestionsLoading = true;
    state.suggestionsError = "";
    if (state.route === "suggested") renderSuggestedPosts();
  }
  try {
    const result = await api("/api/suggested-posts");
    if (!state.authenticated) return;
    state.suggestedPosts = result.suggestions || [];
    state.suggestionsGeneration = result.generation || null;
    state.suggestionsError = "";
  } catch (error) {
    if (!state.authenticated) return;
    state.suggestionsError = error.message;
  } finally {
    state.suggestionsLoading = false;
    state.suggestionsRequest = false;
    if (state.route === "suggested") renderSuggestedPosts();
  }
}

async function retrySuggestionGeneration() {
  if (!state.authenticated || state.suggestionsRetrying) return;
  state.suggestionsRetrying = true;
  state.suggestionsError = "";
  if (state.route === "suggested") renderSuggestedPosts();
  try {
    await api("/api/suggested-posts/generate", {method:"POST"});
    await loadSuggestedPosts(true);
  } catch (error) {
    state.suggestionsError = error.message;
  } finally {
    state.suggestionsRetrying = false;
    if (state.route === "suggested") renderSuggestedPosts();
  }
}

function renderSuggestedPosts() {
  const all = state.suggestedPosts || [];
  const filtered = all.filter(post => {
    if (state.suggestionsFilter === "rejected") return post.suggestion_status === "rejected";
    if (state.suggestionsFilter === "active") {
      return post.suggestion_status !== "rejected" && post.post_status !== "published";
    }
    return true;
  });
  const generation = state.suggestionsGeneration;
  const generationMessage = generation?.status === "running"
    ? `<div class="suggestion-generation" role="status"><span class="suggestion-spinner" aria-hidden="true"></span><span>Generating suggestions from recent Instagram performance and trending topics. This may take a few minutes.</span></div>`
    : generation?.error
      ? `<div class="suggestion-generation suggestion-generation-error" role="alert">${esc(generation.error)}${["failed","incomplete"].includes(generation.status) ? ` <button onclick="retrySuggestionGeneration()" ${state.suggestionsRetrying ? "disabled" : ""}>${state.suggestionsRetrying ? "Retrying…" : "Retry generation"}</button>` : ""}</div>`
      : "";
  const errorMessage = state.suggestionsError
    ? `<div class="suggestion-generation suggestion-generation-error" role="alert">${esc(state.suggestionsError)} <button onclick="loadSuggestedPosts()">Retry</button></div>`
    : "";
  const cards = filtered.map(post => {
    const id = Number(post.id);
    const busy = state.suggestionsBusy.has(id);
    const postStatus = String(post.post_status || "");
    const currentStatus = postStatus || post.suggestion_status || "suggested";
    const statusClass = String(currentStatus).toLowerCase().replace(/[^a-z0-9_-]/g, "-");
    let actions = "";
    if (post.suggestion_status !== "rejected" &&
        !["published", "publishing", "rejected"].includes(postStatus)) {
      if (!postStatus || postStatus === "pending_approval") {
        actions += `<button class="approve-action" ${busy ? "disabled" : ""} onclick="runSuggestionAction(${id},'approve')">Approve &amp; Schedule</button>`;
      }
      actions += `<button class="publish-action" ${busy ? "disabled" : ""} onclick="runSuggestionAction(${id},'publish-now')">Post Now</button>`;
      actions += `<button class="reject-action" ${busy ? "disabled" : ""} onclick="runSuggestionAction(${id},'reject')">Reject</button>`;
    }
    const hashtags = (post.hashtags || []).map(tag => `#${esc(tag)}`).join(" ");
    const scheduled = post.scheduled_at
      ? `<small>Scheduled: ${scheduledDateLabel(post.scheduled_at)} ${scheduledTimeLabel(post.scheduled_at)}</small>`
      : "";
    const photoCredit = post.photographer_name && post.photographer_url && post.image_source_url
      ? `<small class="suggested-photo-credit">Photo by <a href="${esc(post.photographer_url)}" target="_blank" rel="noopener noreferrer">${esc(post.photographer_name)}</a> on <a href="${esc(post.image_source_url)}" target="_blank" rel="noopener noreferrer">Unsplash</a></small>`
      : "";
    return `<article class="suggested-post-card" data-suggestion-id="${id}">
      <img src="${esc(post.image_url || "")}" alt="${esc(post.topic || "Suggested Instagram post")}" loading="lazy" decoding="async" onerror="handleSuggestedImageError(this)">
      <div class="suggested-post-body">
        <div class="suggested-post-status-row"><span class="post-status ${esc(statusClass)}">${esc(currentStatus.replaceAll("_"," ").replace(/\b\w/g, letter => letter.toUpperCase()))}</span>${scheduled}</div>
        <h2>${esc(post.topic || "Suggested post")}</h2>
        <span class="suggested-category">${esc(post.content_category || "Content idea")}</span>
        <small class="suggested-visual-style"><b>Visual concept:</b> ${esc(post.visual_style || "Unsplash editorial photography")}</small>
        ${photoCredit}
        <p class="suggested-caption">${esc(post.caption || "")}</p>
        <p class="suggested-hashtags">${hashtags || "No hashtags available"}</p>
        <p class="suggested-reason"><b>Why this is recommended</b>${esc(post.recommendation_reason || "")}</p>
        <p class="suggested-potential"><b>AI reach potential:</b> ${esc(post.ai_reach_potential || "Unscored")} <small>Prediction only; not actual reach.</small></p>
        <small class="suggested-evidence">${esc(post.performance_basis || "")}</small>
        ${post.post_error ? `<small class="post-management-error">${esc(post.post_error)}</small>` : ""}
        <div class="post-actions">${actions}</div>
      </div>
    </article>`;
  }).join("");
  const empty = state.suggestionsLoading
    ? `<div class="suggestion-empty"><span class="suggestion-spinner" aria-hidden="true"></span><b>Loading suggested posts…</b></div>`
    : state.suggestionsError
      ? ""
      : generation?.status === "running"
        ? `<div class="suggestion-empty">Your suggestions will appear here as soon as generation finishes.</div>`
        : `<div class="suggestion-empty"><b>No suggestions to show.</b><span>New suggestions are generated automatically from available Instagram insights and current trends.</span></div>`;
  $("app-content").innerHTML = `${pageHeader("Suggested Posts","AI-generated ideas informed by Instagram performance and current trends")}
    ${generationMessage}${errorMessage}
    <section class="suggestion-toolbar">
      <div class="suggestion-filters">
        ${["active","rejected","all"].map(filter => `<button class="${state.suggestionsFilter===filter?"active":""}" onclick="setSuggestionsFilter('${filter}')">${filter[0].toUpperCase()+filter.slice(1)}</button>`).join("")}
      </div>
      <small>Predicted reach is an AI estimate, never a reported Instagram metric.</small>
    </section>
    <section class="suggested-posts-grid">${cards || empty}</section>`;
}

function handleSuggestedImageError(image) {
  image.replaceWith(Object.assign(document.createElement("div"), {
    className: "image-fallback",
    textContent: "Unsplash photo unavailable",
  }));
}

function setSuggestionsFilter(filter) {
  state.suggestionsFilter = filter;
  renderSuggestedPosts();
}

async function runSuggestionAction(suggestionId, action) {
  if (state.suggestionsBusy.has(suggestionId)) return;
  if (action === "reject" && !confirm("Reject this suggested post? It will not be scheduled or published.")) return;
  if (action === "publish-now" && !confirm("Publish this suggested post to Instagram now? This is your approval to publish.")) return;
  state.suggestionsBusy.add(suggestionId);
  renderSuggestedPosts();
  try {
    const result = await api(`/api/suggested-posts/${suggestionId}/${action}`, {method:"POST"});
    if (action === "publish-now") showToast(result.message || "Suggested post published successfully.");
    try {
      state.dashboard = await api("/api/dashboard");
      await loadSuggestedPosts(true);
    } catch (refreshError) {
      if (action !== "publish-now") throw refreshError;
      console.error("Post published; dashboard refresh failed.", refreshError);
    }
    if (action === "approve") showToast("Suggested post approved and scheduled.");
    else if (action === "reject") showToast("Suggested post rejected.");
  } catch (error) {
    state.suggestionsError = error.message;
    await loadSuggestedPosts(true);
    alert(error.message);
  } finally {
    state.suggestionsBusy.delete(suggestionId);
    if (state.route === "suggested") renderSuggestedPosts();
  }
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
    let result;
    try {
      result = await api(`/api/posts/${postId}/publish-now`, {method:"POST"});
    } catch (error) {
      try {
        state.dashboard = await api("/api/dashboard");
      } catch (refreshError) {
        console.error("Could not refresh post status after a publishing error.", refreshError);
      }
      if (state.route === "posts") renderPosts();
      alert(error.message);
      return;
    }
    const post = (state.dashboard?.posts || []).find(item => item.id === postId);
    if (post) {
      post.status = result.status;
      post.instagram_id = result.instagram_id;
      post.published_at = result.published_at;
    }
    showToast(result.message || "Post published successfully.");
    try {
      state.dashboard = await api("/api/dashboard");
    } catch (refreshError) {
      console.error("Post published; dashboard refresh failed.", refreshError);
    }
    if (state.route === "calendar") {
      await loadCalendarPosts(true);
    } else if (state.route === "posts") {
      renderPosts();
    }
  } finally {
    state.postsBusy.delete(postId);
    if (state.route === "posts") renderPosts();
  }
}

async function deleteInstagramPost(postId) {
  if (state.postsBusy.has(postId)) return;
  const post = (state.dashboard?.posts || []).find(item => item.id === postId);
  if (!post || post.status !== "published" || !post.instagram_id) return;
  if (!confirm("Are you sure you want to permanently delete this post from Instagram?")) return;
  state.postsBusy.add(postId);
  if (state.route === "posts") renderPosts();
  try {
    const result = await api(`/api/posts/${postId}/instagram`, {method:"DELETE"});
    if (state.dashboard) {
      state.dashboard.posts = (state.dashboard.posts || []).filter(item => item.id !== postId);
    }
    if (state.route === "posts") renderPosts();
    showToast(result.message || "Instagram post deleted successfully.");
    try {
      state.dashboard = await api("/api/dashboard");
    } catch (refreshError) {
      console.error("Instagram post deleted; dashboard refresh failed.", refreshError);
    }
    if (state.route === "posts") renderPosts();
    if (state.route === "calendar") await loadCalendarPosts(true);
  } catch (error) {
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
    let result;
    try {
      result = await api(`/api/posts/${postId}/publish-now`, {method:"POST"});
    } catch (error) {
      alert(error.message);
      return;
    }
    showToast(result.message || "Post published successfully.");
    const post = state.calendarPosts.find(item => item.id === postId);
    state.calendarPosts = state.calendarPosts.filter(item => item.id !== postId);
    try {
      state.dashboard = await api("/api/dashboard");
    } catch (refreshError) {
      console.error("Post published; dashboard refresh failed.", refreshError);
    }
    await loadCalendarPosts(true);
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
  if (!["dashboard","calendar","trends","analytics","insights","posts","suggested"].includes(state.route)) state.route = "dashboard";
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
  if (state.route === "suggested") {
    renderSuggestedPosts();
    loadSuggestedPosts();
  }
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

setInterval(() => {
  if (state.authenticated && state.route === "suggested" &&
      state.suggestionsGeneration?.status === "running") {
    loadSuggestedPosts(true);
  }
}, 5000);

function toggleLoginInstructions() {
  const dropdown = document.querySelector(".login-help-dropdown");
  const content = document.getElementById("loginInstructions");

  if (!dropdown || !content) return;

  const isOpening = content.hidden;

  content.hidden = !isOpening;
  dropdown.classList.toggle("active", isOpening);
}
