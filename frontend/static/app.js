const state = {
  dashboard: null, insights: null, insightsDays: 30, route: "dashboard",
  reelSuggestions: [], reelsLoading: false, reelsBusy: new Set(), reelProvider: null, reelStatusFilter: "waiting",
  suggestedPosts: [], suggestionsGeneration: null, suggestionsLoading: false, trendsBusy: new Set(),
  suggestionsError: "", suggestionsFilter: "active", suggestionsBusy: new Set(),
  suggestionsRequest: null, suggestionsRetrying: false,
  postsFilter: "all", search: "", calendarMonth: null, selectedDate: null,
  calendarView: "month", calendarPosts: [], calendarTimeZone: "Asia/Kolkata", calendarLoading: false,
  calendarError: "", calendarRequest: 0, calendarBusy: new Set(), postsBusy: new Set(),
  postActionLabels: new Map(),
  authenticated: false, csrfToken: "", account: null,
  activeAccountId: null, activeMetaId: null, accounts: [], metaAuthorizations: [],
  insightsLoading: false,
  insightsRequest: null, dashboardRequest: null,
  dashboardUpdatedAt: 0, suggestionsUpdatedAt: 0, reelsUpdatedAt: 0
};
const $ = (id) => document.getElementById(id);
let manualPostRequest = false;
let manualReelRequest = false;
const batchState = { posts: null, reels: null, dismissed: { posts: false, reels: false } };
let batchPollTimer = null;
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

function formatBatchItemStatus(status) {
  const map = {
    queued: "Queued",
    generating: "Generating…",
    processing: "Processing…",
    pending_approval: "Pending Approval",
    ready_for_review: "Pending Approval",
    failed: "Failed"
  };
  return map[status] || status || "Queued";
}

function renderBatchCard(kind, batch) {
  if (!batch || batch.status === "idle" || batchState.dismissed[kind]) return "";
  const isPosts = kind === "posts";
  const label = isPosts ? "Posts Batch" : "Reels Batch";
  const target = Math.max(1, Number(batch.total || batch.target || (isPosts ? 10 : 3)));
  const doneBefore = Math.max(0, Number(batch.existing_before || 0));
  const completed = Math.max(0, Number(batch.completed || 0));
  const failed = Math.max(0, Number(batch.failed || 0));
  const currentTotal = Math.min(target, doneBefore + completed);
  const pct = Math.max(0, Math.min(100, Math.round((currentTotal / target) * 100)));
  const statusLabel = {
    running: "Generating…",
    completed: "Completed",
    partial: "Partial — Ready for Retry",
    failed: "Failed"
  }[batch.status] || batch.status;
  const items = Array.isArray(batch.items) ? batch.items : [];
  const itemsHtml = items.map(item => {
    const itemStatus = String(item.status || "queued");
    const retryNote = Number(item.attempts || 0) > 1 ? ` · Attempt ${Number(item.attempts)}` : "";
    const errorHtml = item.error ? `<small class="batch-item-error">${esc(item.error)}</small>` : "";
    return `<li class="batch-item batch-item-${esc(itemStatus)}">
      <div class="batch-item-main">
        <span class="batch-item-topic" title="${esc(item.topic || "")}">${esc(item.topic || (isPosts ? `Post #${item.index}` : `Reel #${item.reel_id || item.index}`))}</span>
        <span class="batch-item-status">${esc(formatBatchItemStatus(itemStatus))}${esc(retryNote)}</span>
      </div>
      ${errorHtml}
    </li>`;
  }).join("");
  const retryBtn = (batch.status === "partial" || batch.status === "failed")
    ? `<button type="button" class="batch-action-btn" onclick="${isPosts ? "generatePostsManually(document.getElementById('generate-posts-button'))" : "generateReelsManually(document.getElementById('generate-reels-button'))"}">Retry remaining</button>`
    : "";
  const dismissBtn = batch.status !== "running"
    ? `<button type="button" class="batch-dismiss-btn" aria-label="Dismiss ${label}" onclick="dismissBatchStatus('${kind}')">×</button>`
    : "";
  const summaryText = `${currentTotal} / ${target} saved in Pending Approval${failed ? ` · ${failed} failed` : ""}`;
  return `<section class="batch-progress-card batch-${esc(batch.status)}" data-batch-kind="${kind}">
    <div class="batch-progress-head">
      <div class="batch-progress-title">
        <b>${esc(label)}</b>
        <span class="batch-status-pill batch-pill-${esc(batch.status)}">${esc(statusLabel)}</span>
        <small>${esc(summaryText)}</small>
      </div>
      <div class="batch-progress-actions">${retryBtn}${dismissBtn}</div>
    </div>
    <div class="batch-progress-track" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100">
      <div class="batch-progress-fill" style="width:${pct}%"></div>
    </div>
    ${batch.error ? `<div class="batch-progress-error">${esc(batch.error)}</div>` : ""}
    ${items.length ? `<details class="batch-items-details" ${batch.status === "running" || failed ? "open" : ""}>
      <summary>Individual status (${items.length} item${items.length === 1 ? "" : "s"})</summary>
      <ul class="batch-items-list">${itemsHtml}</ul>
    </details>` : ""}
  </section>`;
}

function renderBatchProgress() {
  const container = $("batch-progress-container");
  if (!container) return;
  const html = `${renderBatchCard("posts", batchState.posts)}${renderBatchCard("reels", batchState.reels)}`;
  container.innerHTML = html;
  container.hidden = !html;
}

window.dismissBatchStatus = function (kind) {
  if (kind === "posts" || kind === "reels") {
    batchState.dismissed[kind] = true;
    renderBatchProgress();
  }
};

function stopBatchPolling() {
  if (batchPollTimer) {
    clearTimeout(batchPollTimer);
    batchPollTimer = null;
  }
}

async function pollBatchStatuses() {
  stopBatchPolling();
  if (!state.authenticated) return;
  const shouldPollPosts = batchState.posts?.status === "running";
  const shouldPollReels = batchState.reels?.status === "running";
  if (!shouldPollPosts && !shouldPollReels) return;
  try {
    if (shouldPollPosts) {
      const prevCompleted = batchState.posts?.completed || 0;
      const postStatus = await api("/api/posts/generation-batch/status");
      batchState.posts = postStatus;
      if ((postStatus.completed || 0) > prevCompleted || postStatus.status !== "running") {
        state.dashboardUpdatedAt = 0;
        if (["posts", "dashboard", "trends"].includes(state.route)) void loadDashboard();
      }
    }
    if (shouldPollReels) {
      const prevCompleted = batchState.reels?.completed || 0;
      const reelStatus = await api("/api/reel-suggestions/batch-status");
      batchState.reels = reelStatus;
      if ((reelStatus.completed || 0) > prevCompleted || reelStatus.status !== "running") {
        state.reelsUpdatedAt = 0;
        if (state.route === "reels") void loadReelSuggestions();
      }
    }
    renderBatchProgress();
  } catch (error) {
    console.warn("Batch status poll failed:", error);
  }
  if (batchState.posts?.status === "running" || batchState.reels?.status === "running") {
    batchPollTimer = setTimeout(pollBatchStatuses, 3000);
  }
}

function scheduleBatchPolling() {
  if (!state.authenticated) return;
  if ((batchState.posts?.status === "running" || batchState.reels?.status === "running") && !batchPollTimer) {
    batchPollTimer = setTimeout(pollBatchStatuses, 2000);
  }
}

async function runManualGeneration(kind, button) {
  const isPosts = kind === "posts";
  const flag = isPosts ? manualPostRequest : manualReelRequest;
  if (!state.authenticated || flag || !button || button.disabled) return;
  if (isPosts) manualPostRequest = true; else manualReelRequest = true;
  button.disabled = true;
  const original = button.textContent;
  button.textContent = isPosts ? "Starting posts…" : "Starting reels…";
  try {
    const result = isPosts
      ? await api("/api/posts/generate-extra", {method:"POST"})
      : await api("/api/reel-suggestions/generate", {method:"POST", body:"{}"});
    if (result.started === false) throw new Error(result.message || "Generation is already running.");
    if (result.batch) {
      batchState[kind] = result.batch;
      batchState.dismissed[kind] = false;
      renderBatchProgress();
      scheduleBatchPolling();
    }
    showToast(isPosts
      ? `Post batch started (up to ${result.target || 10} daily posts). All drafts remain Pending Approval.`
      : `Reel batch started (${result.count || result.target || 3} Reels, 4 images + MP4 each). All Reels remain Pending Approval.`);
    if (isPosts) {
      state.dashboardUpdatedAt = 0;
      if (["posts", "dashboard", "trends"].includes(state.route)) void loadDashboard();
    } else {
      state.reelsUpdatedAt = 0;
      void loadReelSuggestions();
    }
  } catch (error) {
    showToast(error.message || "Generation could not be started.");
  } finally {
    button.textContent = original;
    button.disabled = false;
    if (isPosts) manualPostRequest = false; else manualReelRequest = false;
  }
}
window.generatePostsManually = button => runManualGeneration("posts", button);
window.generateReelsManually = button => runManualGeneration("reels", button);
window.openLoginInstructions = function () {
  const modal = document.getElementById("loginInstructions");
  const toggle = document.getElementById("login-help-toggle");
  const dropdown = document.querySelector(".login-help-dropdown");
  if (!modal) {
    console.error("Login instructions modal not found");
    return;
  }
  modal.hidden = false;
  modal.classList.add("is-open");
  modal.style.display = "flex";
  if (dropdown) dropdown.classList.add("active");
  if (toggle) toggle.setAttribute("aria-expanded", "true");
  document.body.classList.add("connect-guide-open");
  const backButton = modal.querySelector(".connect-guide-back");
  if (backButton) backButton.focus({ preventScroll: true });
};
window.closeLoginInstructions = function () {
  const modal = document.getElementById("loginInstructions");
  const toggle = document.getElementById("login-help-toggle");
  const dropdown = document.querySelector(".login-help-dropdown");
  if (!modal) return;
  modal.hidden = true;
  modal.classList.remove("is-open");
  modal.style.display = "none";
  if (dropdown) dropdown.classList.remove("active");
  if (toggle) {
    toggle.setAttribute("aria-expanded", "false");
    toggle.focus({ preventScroll: true });
  }
  document.body.classList.remove("connect-guide-open");
};
window.toggleLoginInstructions = function () {
  const modal = document.getElementById("loginInstructions");
  if (!modal) {
    console.error("Login instructions modal not found");
    return;
  }
  if (modal.hidden) window.openLoginInstructions();
  else window.closeLoginInstructions();
};
document.addEventListener("click", event => {
  const modal = document.getElementById("loginInstructions");
  if (modal && !modal.hidden && event.target === modal) {
    window.closeLoginInstructions();
  }
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape") {
    const modal = document.getElementById("loginInstructions");
    if (modal && !modal.hidden) window.closeLoginInstructions();
  }
});
function showLogin(message = "") {
  state.authenticated = false;
  state.csrfToken = "";
  state.account = null;
  state.activeAccountId = null;
  state.activeMetaId = null;
  state.activeMetaName = null;
  state.accounts = [];
  state.metaAuthorizations = [];
  state.dashboard = null;
  state.insights = null;
  state.suggestedPosts = [];
  state.suggestionsGeneration = null;
  state.calendarPosts = [];
  stopBatchPolling();
  batchState.posts = null;
  batchState.reels = null;
  renderBatchProgress();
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
  const metaName = state.activeMetaName || (state.metaAuthorizations.find(item => item.active)?.display_name);
  $("instagram-account-status").textContent = metaName ? `Connected · ${metaName}` : "Connected account";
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
  renderAccountSelectors();
}

function accountOption(account) {
  const username = account.username ? `@${account.username}` : "Instagram account";
  const suffix = account.connected === false ? " — reconnect needed" : "";
  return `${username}${suffix}`;
}

function renderAccountSelectors() {
  const metaSelect = $("meta-account-select");
  const accountSelect = $("instagram-account-select");
  if (!metaSelect || !accountSelect) return;
  const metas = state.metaAuthorizations || [];
  metaSelect.replaceChildren();
  for (const meta of metas) {
    const option = document.createElement("option");
    option.value = meta.id;
    option.textContent = meta.connected === false
      ? `${meta.display_name} — reconnect needed`
      : `${meta.display_name}${meta.active ? " (active)" : ""}`;
    option.selected = !!meta.active;
    metaSelect.appendChild(option);
  }
  metaSelect.disabled = metas.length === 0;
  accountSelect.replaceChildren();
  for (const account of state.accounts || []) {
    const option = document.createElement("option");
    option.value = account.user_id;
    option.textContent = accountOption(account);
    option.selected = String(account.user_id) === String(state.activeAccountId);
    accountSelect.appendChild(option);
  }
  accountSelect.disabled = (state.accounts || []).length === 0;
  const disconnect = $("disconnect-meta-button");
  if (disconnect) disconnect.disabled = !(state.activeMetaId || metas.some(item => item.active));
}

async function refreshAuthState() {
  const previousAccountId = state.activeAccountId;
  const response = await fetch("/api/auth/me", {
    headers: {"Accept":"application/json"},
    credentials: "same-origin"
  });
  if (!response.ok) throw new Error("Could not verify your Instagram session.");
  const auth = await response.json();
  if (!auth.authenticated) {
    showLogin(auth.reason || "Your session has ended. Please sign in again.");
    return false;
  }
  state.account = auth.account;
  state.csrfToken = auth.csrf_token;
  state.activeAccountId = auth.active_account_id || null;
  if (String(previousAccountId || "") !== String(state.activeAccountId || "")) {
    state.dashboard = null;
    state.dashboardUpdatedAt = 0;
    state.suggestedPosts = [];
    state.suggestionsGeneration = null;
    state.suggestionsUpdatedAt = 0;
    state.reelSuggestions = [];
    state.reelProvider = null;
    state.reelsUpdatedAt = 0;
  }
  state.accounts = auth.accounts || [];
  state.metaAuthorizations = auth.meta_authorizations || [];
  state.activeMetaId = auth.meta?.id || null;
  state.activeMetaName = auth.meta?.display_name || null;
  state.insights = null;
  state.insightsRequest = null;
  showApp(auth.account, auth.csrf_token);
  return true;
}

async function refreshAccountContext() {
  try { await loadDashboard(); } catch (error) { console.error(error); }
  void loadInsights(true);
  await renderRoute();
}

async function switchInstagramAccount(accountId) {
  if (!accountId || accountId === String(state.activeAccountId)) return;
  try {
    await api("/api/auth/accounts/active", {method:"POST", body:JSON.stringify({account_id:accountId})});
    if (await refreshAuthState()) {
      showToast("Instagram account switched. Only its accounts are shown now.");
      await refreshAccountContext();
    }
  } catch (error) { alert(error.message); await refreshAuthState(); }
}

async function switchMetaAccount(metaId) {
  if (!metaId) return;
  const active = (state.metaAuthorizations || []).find(item => item.active);
  if (active && active.id === metaId) return;
  try {
    await api("/api/auth/meta/active", {method:"POST", body:JSON.stringify({meta_id:metaId})});
    if (await refreshAuthState()) {
      showToast("Meta account switched. The Instagram account list was refreshed.");
      await refreshAccountContext();
    }
  } catch (error) { alert(error.message); await refreshAuthState(); }
}

async function addMetaAccount() {
  const button = $("add-meta-button");
  if (button) button.disabled = true;
  try {
    const {url} = await api("/api/auth/instagram-start");
    if (!url) throw new Error("Could not determine the Instagram sign-in URL.");
    window.location.assign(url);
  } catch (error) {
    if (state.authenticated) alert(error.message || "Could not start Instagram sign-in. Please retry.");
    else showLogin(error.message || "Could not start Instagram sign-in. Please retry.");
    if (button) button.disabled = false;
  }
}

async function disconnectActiveMeta() {
  const metaId = state.activeMetaId || (state.metaAuthorizations || []).find(item => item.active)?.id;
  if (!metaId) return;
  if (!confirm("Disconnect this Meta authorization? Other connected Meta authorizations and shared AI content stay intact.")) return;
  try {
    await api(`/api/auth/meta/${encodeURIComponent(metaId)}`, {method:"DELETE"});
    const authed = await refreshAuthState();
    if (authed) {
      showToast("Meta authorization disconnected. Remaining authorizations are unchanged.");
      await refreshAccountContext();
    } else {
      showLogin("That Meta authorization was disconnected and no other authorization is active. Sign in to reconnect.");
    }
  } catch (error) { alert(error.message); await refreshAuthState(); }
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
    state.activeAccountId = auth.active_account_id || null;
    state.accounts = auth.accounts || [];
    state.metaAuthorizations = auth.meta_authorizations || [];
    state.activeMetaId = auth.meta?.id || null;
    state.activeMetaName = auth.meta?.display_name || null;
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
  const seen = new Set();
  const hashtagPattern = /(^|[^\p{L}\p{N}_#])#([\p{L}\p{N}_]+)/gu;
  const caption = String(post.caption ?? "")
    .replace(hashtagPattern, (match, prefix, tag) => {
      const key = tag.toLowerCase();
      if (seen.has(key)) return prefix;
      seen.add(key);
      return `${prefix}#${tag}`;
    })
    .replace(/[ \t]{2,}/g, " ")
    .replace(/[ \t]+\n/g, "\n")
    .replace(/\s+([,.;:!?])/g, "$1")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
  const tags = Array.isArray(post.hashtags) ? post.hashtags : [];
  const hashtags = tags.flatMap(tag => {
    const value = String(tag).trim().replace(/^#+/, "");
    const key = value.toLowerCase();
    if (!value || seen.has(key)) return [];
    seen.add(key);
    return [`#${value}`];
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

function lineChart(seriesMap, premium = false) {
  const keys = Object.keys(seriesMap);
  const dateKeys = [...new Set(keys.flatMap(key => (seriesMap[key] || []).map(point => point.date).filter(Boolean)))].sort();
  const all = keys.flatMap(key => (seriesMap[key] || []).map(p => Number(p.value)).filter(Number.isFinite));
  if (!all.length) return `<div class="chart-empty">No Instagram metric history is available for this period.</div>`;
  const max = Math.max(...all, 1);
  const width = 720, height = 220, left = 48, top = 12, right = 10, bottom = 30;
  const colors = {views:"#805bc5", likes:"#d96eaa", comments:"#a77bc9", reach:"#6842ad"};
  const dateNumbers = dateKeys.map(key => Date.parse(`${key}T00:00:00Z`)).filter(Number.isFinite);
  const minDate = Math.min(...dateNumbers);
  const maxDate = Math.max(...dateNumbers);
  let grid = "";
  for (let i = 0; i <= 4; i++) {
    const y = top + (height - top - bottom) * i / 4;
    grid += `<line x1="${left}" y1="${y}" x2="${width-right}" y2="${y}" stroke="#ececf4"/><text x="5" y="${y+4}" fill="#8b8da2" font-size="10">${number(Math.round(max*(4-i)/4))}</text>`;
  }
  let paths = "";
  const gradients = `<defs>${keys.map(key => `<linearGradient id="tp-line-${key}" x1="0" y1="0" x2="1" y2="0"><stop offset="0%" stop-color="${colors[key]}"/><stop offset="100%" stop-color="${key === "likes" ? "#a84f88" : "#6842ad"}"/></linearGradient><linearGradient id="tp-area-${key}" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="${colors[key]}" stop-opacity=".23"/><stop offset="100%" stop-color="${colors[key]}" stop-opacity=".015"/></linearGradient>`).join("")}</defs>`;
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
    let segmentDetails = [];
    const appendSegment = () => {
      if (segment.length > 1) {
        const points = segment.join(" ");
        const coordinates = segmentDetails.map(point => ({x:Number(point.x), y:Number(point.y)}));
        let curve = `M ${coordinates[0].x} ${coordinates[0].y}`;
        for (let index = 1; index < coordinates.length; index++) {
          const previous = coordinates[index - 1];
          const current = coordinates[index];
          const midpointX = (previous.x + current.x) / 2;
          const midpointY = (previous.y + current.y) / 2;
          curve += ` Q ${previous.x} ${previous.y} ${midpointX} ${midpointY}`;
        }
        const firstX = coordinates[0].x;
        const last = coordinates[coordinates.length - 1];
        curve += ` T ${last.x} ${last.y}`;
        paths += `<path class="area-fill ${key}" d="${curve} L ${last.x} ${height-bottom} L ${firstX} ${height-bottom} Z" fill="url(#tp-area-${key})"/>`;
        paths += `<path class="premium-line ${key}" d="${curve}" fill="none" stroke="url(#tp-line-${key})" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round"/>`;
      }
      segment = [];
      segmentDetails = [];
    };
    (seriesMap[key] || []).forEach((point,index) => {
      if (point.value === null || point.value === undefined || !Number.isFinite(Number(point.value))) {
        appendSegment();
        return;
      }
      const x = xForDate(point.date, index);
      const y = top + (height-top-bottom) * (1 - Number(point.value)/max);
      segment.push(`${x.toFixed(1)},${y.toFixed(1)}`);
      segmentDetails.push({x:x.toFixed(1), y:y.toFixed(1), value:Number(point.value), date:point.date});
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
  return `<svg class="line-chart${premium ? " premium-line-chart" : ""}" viewBox="0 0 ${width} ${height}" role="img" aria-label="Instagram post views, likes and comments by publish date">${gradients}${grid}${paths}${labels}</svg>`;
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
  if (state.insightsRequest) return state.insightsRequest;
  state.insightsLoading = true;
  if (state.route === "insights") renderInsights();
  const request = (async () => {
    try {
      const insights = await api(`/api/instagram/insights?days=${state.insightsDays}&refresh=${forceRefresh}`);
      if (!state.authenticated) return;
      state.insights = insights;
      _saveInsightsSessionCache(insights);
      setConnection(state.insights);
    } catch (error) {
      if (!state.authenticated) return;
      state.insights = {connected:false, reason:error.message, account:null, metrics:{}, published_posts:[], unavailable:[{metric:"account",reason:error.message}]};
      setConnection(state.insights);
    } finally {
      state.insightsLoading = false;
      state.insightsRequest = null;
      if (state.authenticated) {
        if (state.route === "insights") renderInsights();
        if (state.route === "dashboard") renderDashboard();
      }
    }
  })();
  state.insightsRequest = request;
  return request;
}

async function loadDashboard() {
  if (!state.authenticated) return;
  if (state.dashboardRequest) return state.dashboardRequest;
  const previous = state.dashboard;
  const request = (async () => {
    try {
      const dashboard = await api("/api/dashboard");
      if (!state.authenticated) return;
      state.dashboard = dashboard;
      state.dashboardUpdatedAt = Date.now();
      _saveDashboardSessionCache(dashboard);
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
      if (state.route === "dashboard") renderDashboard();
      if (state.route === "insights") renderInsights();
      if (state.route === "analytics") renderAnalytics();
      if (state.route === "posts") renderPosts();
      if (state.route === "calendar") loadCalendarPosts();
    } finally {
      state.dashboardRequest = null;
    }
  })();
  state.dashboardRequest = request;
  return request;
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
  const mediaCount = Number(state.insights?.account?.media_count);
  const publishedMediaCount = Number.isFinite(mediaCount)
    ? Math.max(mediaCount, (state.insights?.published_posts || []).length)
    : Number(counts.published || 0);
  const localUnpublishedCount = Math.max(0, Number(counts.total || 0) - Number(counts.published || 0));
  const totalCount = Math.max(Number(counts.total || 0), publishedMediaCount + localUnpublishedCount);
  const cards = [
    ["▣","Total Posts",totalCount,null,"purple"],
   
    ["◷","Scheduled Posts",counts.scheduled ?? 0,null,"blue"],
    ["◆","Published Posts",publishedMediaCount,null,"green"],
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
  const imageUsage = state.dashboard?.daily_image_usage || {};
  const todayGenerated = imageUsage.generated ?? 0;
  const target = imageUsage.target ?? 15;
  const dailyTarget = state.dashboard?.daily_target ?? target;
  const imageGenerationNotice = imageUsage.error
    ? `<div class="api-warning"><b>Image generation paused</b><p>${esc(imageUsage.error)}</p></div>`
    : todayGenerated >= target
      ? `<div class="api-warning"><b>Daily image limit reached</b><p>No more images will be generated today (${todayGenerated}/${target}).</p></div>`
      : "";
  const trendRefresh = state.dashboard?.trend_last_refresh;
  const dailyRun = state.dashboard?.daily_run;
  const runError = String(dailyRun?.error || "").replace(/^permanent:\s*/i, "");
  const dailyRunNotice = dailyRun?.status === "running"
    ? `<div class="api-warning"><b>Technology draft generation running</b><p>${Number(dailyRun.generated_count||0)} of ${dailyTarget} completed today. New drafts appear in Pending Approval after their images are saved.</p></div>`
    : ["incomplete","failed"].includes(dailyRun?.status)
      ? `<div class="api-warning"><b>Technology draft generation ${dailyRun.status}</b><p>${esc(runError || `Generated ${Number(dailyRun.generated_count||0)} of ${dailyTarget} drafts. Scheduled recovery will retry when allowed.`)}</p></div>`
      : "";
  const trendDiscovery = state.dashboard?.trend_discovery || {};
  const trendDiscoveryNotice = trendDiscovery.status === "failed"
    ? `<div class="api-warning"><b>Technology trend refresh failed</b><p>${esc(trendDiscovery.error || "Trend feeds could not be refreshed. The last successful topics are preserved.")}</p></div>`
    : "";
  const engagementRate = latestMetric(metrics.engagement_rate);
  const engagementReason = unavailableReason(state.insights, "engagement_rate");
  $("app-content").innerHTML = `
    ${pageHeader(`Welcome back${state.account?.username ? `, @${esc(state.account.username)}` : ""}!`, "Here's your Instagram performance overview",
      `<button class="secondary" onclick="navigate('calendar')">View Calendar &nbsp;→</button>`)}
    ${state.insights?.stale ? `<div class="api-warning"><b>Showing cached Instagram data</b><p>${esc(state.insights.stale_reason || "The latest metrics could not be refreshed.")}</p></div>` : ""}
    ${imageGenerationNotice}
    ${dailyRunNotice}
    ${trendDiscoveryNotice}
    <section class="summary-grid">
      <article class="summary-card purple"><div class="summary-icon">✦</div><div><b>${todayGenerated} / ${target}</b><small>Images Generated Today</small></div></article>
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
  return {
    label: metric[0].toUpperCase() + metric.slice(1),
    value: latestMetric(data?.metrics?.[metric]),
    reason: unavailableReason(data, metric)
  };
}

function instagramStat(icon, label, value, reason) {
  return `<div class="instagram-stat"><span>${icon}</span><div><b>${value === null || value === undefined ? metricUnavailable(reason) : number(value)}</b><small>${label}</small></div></div>`;
}

function renderPostChart(performance, loading = false, premium = false) {
  if (loading && !performance.length) return `<div class="chart-empty">Loading Instagram performance…</div>`;
  if (!performance.length) return `<div class="chart-empty">No published Instagram posts are available for charting in this period.</div>`;
  const data = {
    views: performance.map(point => ({date:point.date,value:point.views})),
    likes: performance.map(point => ({date:point.date,value:point.likes})),
    comments: performance.map(point => ({date:point.date,value:point.comments}))
  };
  if (!premium) return lineChart(data);
  const totals = ["views", "likes", "comments"].map(key => ({
    key,
    label: key[0].toUpperCase() + key.slice(1),
    value: performance.reduce((sum, point) => {
      const value = Number(point[key]);
      return sum + (Number.isFinite(value) ? Math.max(0, value) : 0);
    }, 0)
  }));
  const total = totals.reduce((sum, item) => sum + item.value, 0);
  const circumference = 2 * Math.PI * 42;
  let offset = 0;
  const arcs = totals.map(item => {
    const length = total ? item.value / total * circumference : 0;
    const arc = `<circle class="donut-segment ${item.key}" cx="60" cy="60" r="42" stroke-dasharray="${length} ${circumference - length}" stroke-dashoffset="${-offset}"><title>${item.label}: ${number(item.value)}</title></circle>`;
    offset += length;
    return arc;
  });
  const maximum = Math.max(...totals.map(item => item.value), 1);
  const bars = totals.map((item, index) => {
    const y = 29 + index * 43;
    const width = item.value / maximum * 255;
    return `<g class="metric-bar ${item.key}"><text x="0" y="${y + 4}">${item.label}</text><rect x="88" y="${y - 10}" width="255" height="16" rx="8" class="bar-track"/><rect x="88" y="${y - 10}" width="${width}" height="16" rx="8" class="bar-fill"/><text x="355" y="${y + 4}" class="bar-value">${number(item.value)}</text><title>${item.label}: ${number(item.value)}</title></g>`;
  }).join("");
  return `<div class="premium-chart-suite"><div class="premium-chart-main"><div class="chart-legend"><span class="views">● Views</span><span class="likes">● Likes</span><span class="comments">● Comments</span></div>${lineChart(data, true)}</div><div class="premium-chart-details"><article class="premium-chart-card"><div class="premium-chart-heading"><h3>Performance mix</h3><small>Totals across loaded posts</small></div><div class="donut-chart-wrap"><svg class="donut-chart" viewBox="0 0 120 120" role="img" aria-label="Views, likes and comments share"><circle class="donut-track" cx="60" cy="60" r="42"/>${arcs}<circle class="donut-center" cx="60" cy="60" r="29"/><text class="donut-total" x="60" y="58" text-anchor="middle">${number(total)}</text><text class="donut-caption" x="60" y="72" text-anchor="middle">combined metrics</text></svg><div class="donut-legend">${totals.map(item => `<span class="${item.key}"><i></i><b>${item.label}</b><small>${number(item.value)}</small></span>`).join("")}</div></div></article><article class="premium-chart-card"><div class="premium-chart-heading"><h3>Metric comparison</h3><small>Totals across loaded posts</small></div><svg class="horizontal-bars" viewBox="0 0 440 150" role="img" aria-label="Horizontal comparison of views, likes and comments">${bars}</svg></article></div></div>`;
}

function renderTopPost(post) {
  return `<article class="panel top-post"><div class="section-head"><div><h2>Top Performing Post</h2></div><span class="top-badge">🔥 Top Post</span></div><div class="top-post-body">${post.image_url ? `<img src="${esc(post.image_url)}" alt="${esc(post.caption || "Instagram post")}" loading="lazy" decoding="async">` : `<div class="image-fallback">Image unavailable</div>`}<div class="top-post-info"><b>${esc(post.caption || "Caption unavailable")}</b><small class="top-post-date">${dateLabel(post.published_at)}</small><div class="post-metrics"><span class="metric-views"><i>◉</i><b>${number(post.insights?.views)}</b><small>Views</small></span><span class="metric-likes"><i>♥</i><b>${number(post.likes)}</b><small>Likes</small></span><span class="metric-comments"><i>○</i><b>${number(post.comments)}</b><small>Comments</small></span></div></div></div></article>`;
}

function postCardMini(post, index) {
  return `<button class="recent-post" onclick="openInsightPost(${index})">${post.image_url ? `<img src="${esc(post.image_url)}" alt="${esc(post.caption || "Instagram post")}" loading="lazy" decoding="async">` : `<span class="image-fallback">No image</span>`}<span><b>${esc(post.caption || "Caption unavailable")}</b><small>${esc(dateLabel(post.published_at))}</small><small>♥ ${number(post.likes)} · ○ ${number(post.comments)} · ◉ ${number(post.insights?.views)}</small></span></button>`;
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
  const unavailableReasons = (data.unavailable || []).map(item => `<li><b>${esc(item.metric)}</b>: ${esc(item.reason)}</li>`).join("");
  if (state.insightsLoading && !state.insights) {
    $("app-content").innerHTML = `${pageHeader("Instagram Insights","Loading account and post performance…")}<div class="chart-empty" role="status">Loading Instagram Insights…</div>`;
    return;
  }
  const cards = [
    ["◉", "Views", latestMetric(metrics.views), metrics.views, unavailableReason(data, "views"), "views"],
    ["◎", "Accounts Reached", latestMetric(metrics.reach), metrics.reach, unavailableReason(data, "reach"), "reach"],
    ["♥", likes.label, likes.value, metrics.likes, likes.reason, "likes"],
    ["○", comments.label, comments.value, metrics.comments, comments.reason, "comments"]
  ];
  $("app-content").innerHTML = `${pageHeader("Instagram Insights", data.connected ? `Last refreshed ${dateLabel(data.refreshed_at)} · ${timeLabel(data.refreshed_at)}` : "Instagram connection unavailable", `<div class="insight-controls"><select onchange="changeInsightsDays(this.value)"><option value="7" ${state.insightsDays===7?"selected":""}>Last 7 Days</option><option value="30" ${state.insightsDays===30?"selected":""}>Last 30 Days</option><option value="90" ${state.insightsDays===90?"selected":""}>Last 90 Days</option></select><button class="secondary" onclick="refreshInsights()">↻ Refresh Insights</button></div>`)}${data.connected ? "" : `<div class="api-warning"><b>Instagram metrics unavailable</b><p>${esc(data.reason || "Reconnect Instagram and verify that the account has granted the required insights permissions.")}</p></div>`}${data.stale ? `<div class="api-warning"><b>Showing cached Instagram data</b><p>${esc(data.stale_reason || "The latest metrics could not be refreshed.")}</p></div>` : ""}${unavailableReasons ? `<details class="permission-details"><summary>Permission or API availability details</summary><ul>${unavailableReasons}</ul></details>` : ""}<section class="insights-cards">${cards.map(card => insightCard(...card)).join("")}</section><section class="insights-grid"><article class="panel performance-card"><div class="section-head"><h2>Performance Overview</h2></div>${renderPostChart(data.performance || [], state.insightsLoading, true)}</article><article class="panel engagement-card"><div class="section-head"><h2>Engagement</h2></div><div class="engagement-metrics">${engagementMini("Engagement Rate",latestMetric(metrics.engagement_rate),unavailableReason(data,"engagement_rate"),"percent")}${engagementMini("Total Followers",data.account?.followers_count ?? null,unavailableReason(data,"total_followers"))}${engagementMini("Profile Visits",latestMetric(metrics.profile_views),unavailableReason(data,"profile_views"))}${engagementMini("Website Clicks",latestMetric(metrics.website_clicks),unavailableReason(data,"website_clicks"))}${engagementMini("Shares",latestMetric(metrics.shares),unavailableReason(data,"shares"))}${engagementMini("Saves",latestMetric(metrics.saves),unavailableReason(data,"saves"))}${engagementMini("Accounts Engaged",latestMetric(metrics.accounts_engaged),unavailableReason(data,"accounts_engaged"))}</div></article></section><section class="panel post-performance"><div class="section-head"><div><h2>Post Performance</h2><small>Recently published Instagram posts</small></div></div><div class="published-grid">${posts.length ? posts.map((post,index)=>postPerformanceCard(post,index)).join("") : `<div class="empty-block">No published Instagram posts are available.</div>`}</div></section>`;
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
  const scheduledTime = `${scheduledDateLabel(post.scheduled_at)} | ${scheduledTimeLabel(post.scheduled_at)}`;
  const isReel = post.post_type === "reel";
  return `<article class="calendar-post-card">
    <div class="calendar-post-image">${isReel && post.video_url
      ? `<video class="w-full h-full object-cover object-center" muted playsinline preload="metadata" src="${esc(post.video_url)}"></video>`
      : post.image_url
      ? `<img class="w-full h-full object-cover object-center" src="${esc(post.image_url)}" alt="Scheduled post image" onerror="this.style.display='none';this.nextElementSibling.style.display='grid'"><div class="calendar-image-fallback" style="display:none">Image unavailable</div>`
      : `<div class="calendar-image-fallback">Image unavailable</div>`}</div>
    <div class="calendar-post-content">
      <div class="calendar-post-meta"><strong>${esc(scheduledTime || "Time unavailable")}</strong><span class="calendar-post-status ${esc(post.status)}">${esc(post.status === "failed" ? "Failed" : String(post.status || "scheduled").replaceAll("_"," "))}</span><span class="calendar-platforms" title="Instagram"><span aria-label="Instagram">◎</span></span></div>
      <strong class="calendar-post-title">${esc(post.topic || "Untitled Post")}</strong>
      <p class="calendar-post-caption">${esc(caption || "Caption unavailable")}</p>
      ${post.status === "failed" && post.error ? `<small class="post-management-error">${esc(post.error)}</small>` : ""}
    ${isReel ? `<div class="calendar-post-actions">
      ${["approved","scheduled"].includes(post.status) && !post.instagram_id ? `<button class="publish-action" ${busy?"disabled":""} onclick="publishCalendarPost(${post.id})">${busy?"Publishing…":"Post Now"}</button>` : ""}
      <button class="reject-action" ${busy?"disabled":""} onclick="rejectCalendarReel(${post.id},${post.reel_id})">Reject</button>
    </div>` : `<div class="calendar-post-actions">
      ${["approved","scheduled","failed"].includes(post.status) && !post.instagram_id ? `<button class="publish-action" ${busy?"disabled":""} onclick="publishCalendarPost(${post.id})">${busy?"Publishing…":"Post Now"}</button>` : ""}
      <button class="reject-action" ${busy?"disabled":""} onclick="rejectCalendarPost(${post.id})">Reject</button>
    </div>`}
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
    const sourceLink=/^https?:\/\//i.test(t.url||"")?`<a href="${esc(t.url)}" target="_blank" rel="noopener noreferrer">Open source</a>`:"";
    const popularity=t.popularity!==null&&t.popularity!==undefined?`Approx. search volume ${number(t.popularity)} (Google Trends)`:"Popularity not reported by source";
    const busy=state.trendsBusy.has(Number(t.id));
    const summary=t.summary?`<details><summary>Article summary</summary><p>${esc(t.summary)}</p></details>`:"";
    return `<article><span>${i+1}</span><div><b title="Original headline: ${esc(t.topic)}">${title}</b><small>${esc(t.source||"Trend source")} · ${esc(t.category||"Trending")}</small><small>${tagText||"Suggested hashtags unavailable"} · Discovered ${esc(t.discovered_at?dateLabel(t.discovered_at)+" "+timeLabel(t.discovered_at):"Recently")}</small><small>${sourceLink}</small>${summary}</div><strong>${popularity}<button class="primary" type="button" ${busy?"disabled":""} onclick="generatePostFromTrend(${Number(t.id)})">${busy?"Generating…":"Generate draft"}</button></strong></article>`;
  }).join(""):'<div class="empty-block">No trends discovered yet.</div>'}</div></section>`;
}

async function generatePostFromTrend(trendId) {
  const id=Number(trendId);
  if (!Number.isInteger(id) || id<1 || state.trendsBusy.has(id)) return;
  state.trendsBusy.add(id);
  if (state.route==="trends") renderTrends();
  try {
    const result=await api(`/api/trends/${id}/generate-post`, {method:"POST"});
    state.dashboard=await api("/api/dashboard");
    showToast(result.status==="pending_approval" ? "Draft is ready under Pending Approval." : `This topic already has a post with status ${result.status}.`);
    if (state.route==="trends") renderTrends();
  } catch (error) {
    alert(error.message);
  } finally {
    state.trendsBusy.delete(id);
    if (state.route==="trends") renderTrends();
  }
}

function renderAnalytics() {
  const metrics = state.insights?.metrics || {};
  const data = state.insights || {};
  const likes = displayedPostMetric(data, "likes");
  const comments = displayedPostMetric(data, "comments");
  $("app-content").innerHTML = `${pageHeader("Analytics","Publishing and Instagram performance analytics")}<section class="insights-cards">${insightCard("◉","Views",latestMetric(metrics.views),metrics.views,unavailableReason(data,"views"),"views")}${insightCard("♥",likes.label,likes.value,metrics.likes,likes.reason,"likes")}${insightCard("○",comments.label,comments.value,metrics.comments,comments.reason,"comments")}${insightCard("◎","Accounts Reached",latestMetric(metrics.reach),metrics.reach,unavailableReason(data,"reach"),"reach")}</section><section class="panel performance-card"><div class="section-head"><h2>Publishing Performance</h2></div>${renderPostChart(data.performance || [], state.insightsLoading, true)}</section>`;
}

function postsWithInstagramMedia() {
  const localPosts = (state.dashboard?.posts || []).map(post => ({...post}));
  const localByInstagramId = new Map(
    localPosts.filter(post => post.instagram_id).map(post => [String(post.instagram_id), post])
  );
  for (const media of (state.insights?.published_posts || [])) {
    const instagramId = String(media.instagram_id || "");
    if (!instagramId) continue;
    const local = localByInstagramId.get(instagramId);
    const accessiblePost = {
      ...local,
      id: local?.id ?? `instagram-${instagramId}`,
      source: "instagram",
      instagram_id: instagramId,
      status: local?.status || "published",
      topic: media.topic || local?.topic || media.caption || "Instagram post",
      caption: media.caption || local?.caption || "",
      image_url: media.image_url || media.thumbnail_url || local?.image_url || null,
      published_at: media.published_at || local?.published_at || null,
      created_at: media.published_at || local?.created_at || null,
      format: media.format || null,
      instagram_permalink: media.permalink || null,
    };
    if (local) Object.assign(local, accessiblePost);
    else localPosts.push(accessiblePost);
  }
  return localPosts.sort((first, second) =>
    String(second.published_at || second.created_at || "").localeCompare(
      String(first.published_at || first.created_at || "")
    )
  );
}

function renderPosts() {
  const posts = postsWithInstagramMedia();
  const statusFilters = window.TrendPilotPostStatus;
  if (!statusFilters.filters.includes(state.postsFilter)) state.postsFilter = "all";
  const selected = statusFilters.filter(posts, state.postsFilter);
  const filtered = selected.filter(p=>!state.search || `${p.topic||""} ${p.caption||""} ${(p.hashtags||[]).join(" ")}`.toLowerCase().includes(state.search));
  const counts = Object.fromEntries(statusFilters.filters.map(filter => [
    filter,
    filter === "all" ? statusFilters.filter(posts, "all").length : statusFilters.filter(posts, filter).length,
  ]));
  $("app-content").innerHTML = `${pageHeader("Posts","Manage your generated and published Instagram posts")}<section class="posts-page-toolbar posts-page-toolbar-reference"><div class="posts-status-tabs">${statusFilters.filters.map(s=>`<button class="${state.postsFilter===s?"active":""}" aria-pressed="${state.postsFilter===s}" onclick="setPostsFilter('${s}')">${statusFilters.labels[s]} <span>${counts[s]}</span></button>`).join("")}</div><div class="posts-tools"><input id="posts-search" type="search" placeholder="Search posts..." value="${esc(state.search)}" oninput="updatePostsSearch(this.value,this.selectionStart)"><button class="posts-import-action" onclick="document.getElementById('generated-image-zip').click()">Import</button><input id="generated-image-zip" type="file" accept=".zip,application/zip" hidden onchange="importGeneratedImageZip(this)"></div></section><section class="posts-management-grid posts-image-grid">${filtered.length?filtered.map(p=>{
    let actions = `<button class="post-preview-action" data-post-id="${esc(String(p.id))}" onclick="previewPost(this.dataset.postId)">Preview</button>`;
    const busy = state.postsBusy.has(p.id);
    if (p.status==="pending_approval") actions+=`<button class="edit-action" onclick="editGeneratedPost(${Number(p.id)})">Edit</button><button class="approve-action" ${busy?"disabled":""} onclick="approveDraft(${Number(p.id)})">Approve</button><button class="reject-action" ${busy?"disabled":""} onclick="rejectPost(${Number(p.id)})">Reject</button>`;
    else if (p.status==="scheduled" || p.status==="approved") actions+=`<button class="publish-action" ${busy?"disabled":""} onclick="publishLocalPost(${Number(p.id)})">Post Now</button><button class="reject-action" ${busy?"disabled":""} onclick="rejectPost(${Number(p.id)})">Reject</button>`;
    else if (p.status==="published" && !String(p.id).startsWith("instagram-")) actions+=`<button class="delete-instagram-action" ${busy?"disabled":""} onclick="deleteInstagramPost('${esc(String(p.id))}')">Delete</button>`;
    const image = p.image_url
      ? `<img class="w-full h-full object-cover object-center" src="${esc(p.image_url)}" alt="${esc(p.topic||"Instagram post")}" loading="lazy" decoding="async" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><div class="image-fallback" hidden>Image unavailable</div>`
      : `<div class="image-fallback">Image unavailable</div>`;
    const status = String(p.status || "unknown");
    const visibleStatus = busy ? (state.postActionLabels.get(p.id) || "Processing") : status;
    const statusBadge = `<span class="post-status ${esc(visibleStatus.toLowerCase().replace(/[^a-z0-9_-]/g, "-"))}" ${busy ? 'role="status" aria-live="polite"' : ""}>${busy ? '<i class="post-status-spinner" aria-hidden="true"></i>' : ""}${esc(visibleStatus.replaceAll("_"," ").replace(/\b\w/g, letter => letter.toUpperCase()))}</span>`;
    return `<article class="post-management-card post-image-card"><div class="post-image-wrap">${image}${busy?statusBadge:""}</div><div class="post-actions">${actions}</div></article>`;
  }).join(""):'<div class="empty-block">No posts found.</div>'}</section>`;
}

function updatePostsSearch(value, caretPosition) {
  state.search = String(value || "").toLowerCase();
  renderPosts();
  const search = $("posts-search");
  if (search) {
    search.focus();
    const caret = Math.min(Number(caretPosition) || 0, search.value.length);
    search.setSelectionRange(caret, caret);
  }
}

async function importGeneratedImageZip(input) {
  const file = input.files?.[0];
  if (!file) return;
  const form = new FormData();
  form.append("file", file);
  try {
    const response = await fetch("/api/posts/import-zip", {
      method:"POST", body:form, credentials:"same-origin",
      headers: state.csrfToken ? {"X-CSRF-Token":state.csrfToken} : {}
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.detail || "Image ZIP import failed.");
    state.dashboard = await api("/api/dashboard");
    if (state.route === "posts") renderPosts();
    showToast(`${result.imported} image${result.imported === 1 ? "" : "s"} imported to drafts for review.`);
  } catch (error) { alert(error.message); }
  finally { input.value = ""; }
}

function previewPost(postId) {
  const post = postsWithInstagramMedia().find(item => String(item.id) === String(postId));
  if (!post) return;
  const details = [
    ["Status", String(post.status || "Unknown").replaceAll("_", " ")],
    ["Format", post.format || "Instagram media"],
    ["Created", post.created_at ? `${dateLabel(post.created_at)} ${timeLabel(post.created_at)}` : "Unavailable"],
    post.approved_at && ["Approved", `${dateLabel(post.approved_at)} ${timeLabel(post.approved_at)}`],
    post.scheduled_at && ["Scheduled", `${scheduledDateLabel(post.scheduled_at)} ${scheduledTimeLabel(post.scheduled_at)}`],
    post.published_at && ["Published", `${dateLabel(post.published_at)} ${timeLabel(post.published_at)}`],
    post.instagram_id && ["Instagram media ID", post.instagram_id],
  ].filter(Boolean);
  let suppliedHashtags = post.hashtags || [];
  if (typeof suppliedHashtags === "string") {
    try {
      const parsed = JSON.parse(suppliedHashtags);
      suppliedHashtags = Array.isArray(parsed) ? parsed : suppliedHashtags.split(/[\s,]+/);
    } catch { suppliedHashtags = suppliedHashtags.split(/[\s,]+/); }
  }
  if (!Array.isArray(suppliedHashtags)) suppliedHashtags = [];
  const captionHashtags = String(post.caption || "").match(/#[\p{L}\p{N}_]+/gu) || [];
  const hashtags = [...suppliedHashtags, ...captionHashtags]
    .map(tag => `#${String(tag).trim().replace(/^#+/, "")}`)
    .filter((tag, index, tags) => tag !== "#" && tags.findIndex(item => item.toLowerCase() === tag.toLowerCase()) === index);
  const detailRows = details.map(([label, value]) => `<div class="post-preview-detail"><small>${esc(label)}</small><span>${esc(value)}</span></div>`).join("");
  const modal = document.createElement("div");
  modal.className = "detail-modal post-preview-modal";
  modal.innerHTML = `<div class="detail-backdrop" onclick="this.parentElement.remove()"></div><article class="detail-dialog post-preview-dialog"><button class="detail-close" aria-label="Close preview" onclick="this.closest('.detail-modal').remove()">×</button><div class="post-preview-grid">${post.image_url ? `<img src="${esc(post.image_url)}" alt="${esc(post.topic || "Instagram post")}" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><div class="image-fallback" hidden>Image unavailable</div>` : `<div class="image-fallback">Image unavailable</div>`}<div class="post-preview-copy"><small class="dialog-label">${esc(String(post.status || "Post").replaceAll("_", " "))} post details</small><h2>${esc(post.topic || "Instagram post")}</h2><h3>Description</h3><p class="post-preview-caption">${esc(post.caption || "Description unavailable")}</p><h3>Hashtags</h3><p class="post-preview-hashtags">${hashtags.length ? hashtags.map(tag => esc(tag)).join(" ") : "No hashtags"}</p><div class="post-preview-details">${detailRows}</div>${post.instagram_permalink ? `<a class="dialog-link" href="${esc(post.instagram_permalink)}" target="_blank" rel="noopener noreferrer">View on Instagram</a>` : ""}</div></div></article>`;
  document.body.appendChild(modal);
}

function previewGeneratedPost(postId) { previewPost(postId); }

function editGeneratedPost(postId) {
  const post = (state.dashboard?.posts || []).find(item => item.id === postId);
  if (!post || post.status !== "pending_approval") return;
  const modal = document.createElement("div");
  modal.className = "detail-modal";
  modal.innerHTML = `<div class="detail-backdrop" onclick="this.parentElement.remove()"></div><article class="detail-dialog image-edit-dialog"><button class="detail-close" onclick="this.closest('.detail-modal').remove()">×</button><h2>Edit draft</h2><label>Topic<input id="edit-image-topic" value="${esc(post.topic || "")}"></label><label>Caption<textarea id="edit-image-caption">${esc(post.caption || "")}</textarea></label><label>Hashtags (comma separated)<input id="edit-image-hashtags" value="${esc((post.hashtags || []).join(", "))}"></label><div class="post-edit-actions"><button class="approve-action" onclick="saveGeneratedPostEdit(${post.id},this)">Save changes</button><button class="regenerate-action" onclick="this.closest('.detail-modal').remove();regenerateDraft(${post.id})">Regenerate image and caption</button></div></article>`;
  document.body.appendChild(modal);
}

async function saveGeneratedPostEdit(postId, button) {
  const dialog = button.closest(".detail-modal");
  try {
    await api(`/api/posts/${postId}`, {method:"PATCH", body:JSON.stringify({
      topic:dialog.querySelector("#edit-image-topic").value.trim(),
      caption:dialog.querySelector("#edit-image-caption").value.trim(),
      hashtags:dialog.querySelector("#edit-image-hashtags").value.split(",").map(tag=>tag.trim().replace(/^#/,"")).filter(Boolean)
    })});
    state.dashboard = await api("/api/dashboard");
    dialog.remove(); renderPosts(); showToast("Draft changes saved. Human approval is still required.");
  } catch (error) { alert(error.message); }
}

async function loadSuggestedPosts(silent = false) {
  if (!state.authenticated) return;
  if (state.suggestionsRequest) return state.suggestionsRequest;
  if (!silent) {
    state.suggestionsLoading = true;
    state.suggestionsError = "";
    if (state.route === "suggested") renderSuggestedPosts();
  }
  const request = (async () => {
    try {
      const result = await api("/api/suggested-posts");
      if (!state.authenticated) return;
      state.suggestedPosts = result.suggestions || [];
      state.suggestionsGeneration = result.generation || null;
      state.suggestionsError = "";
      state.suggestionsUpdatedAt = Date.now();
      _saveAccountSessionCache("suggested", result);
    } catch (error) {
      if (!state.authenticated) return;
      state.suggestionsError = error.message;
    } finally {
      state.suggestionsLoading = false;
      state.suggestionsRequest = null;
      if (state.route === "suggested") renderSuggestedPosts();
    }
  })();
  state.suggestionsRequest = request;
  return request;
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
    ? `<div class="suggestion-generation" role="status"><span class="suggestion-spinner" aria-hidden="true"></span><span>Preparing your suggestions…</span></div>`
    : "";
  const errorMessage = state.suggestionsError
    ? `<div class="suggestion-generation suggestion-generation-error" role="alert">Suggestions could not be loaded. <button onclick="loadSuggestedPosts()">Try again</button></div>`
    : "";
  const cards = filtered.map(post => {
    const id = Number(post.id);
    const busy = state.suggestionsBusy.has(id);
    const postStatus = String(post.post_status || "");
    let actions = "";
    if (post.suggestion_status !== "rejected" &&
        !["published", "publishing", "rejected"].includes(postStatus)) {
      if (!postStatus || postStatus === "pending_approval") {
        actions += `<button class="approve-action" ${busy ? "disabled" : ""} onclick="runSuggestionAction(${id},'approve')">Approve &amp; Schedule</button>`;
      }
      actions += `<button class="reject-action" ${busy ? "disabled" : ""} onclick="runSuggestionAction(${id},'reject')">Reject</button>`;
    }
    const caption = String(post.caption || "Caption unavailable");
    const shortCaption = caption.length > 150 ? `${caption.slice(0,147).trimEnd()}…` : caption;
    return `<article class="post-management-card suggested-post-card" data-suggestion-id="${id}">
      ${post.image_url ? `<img class="w-full h-full object-cover object-center" src="${esc(post.image_url)}" alt="${esc(post.topic || "Suggested post")}" loading="lazy" decoding="async" onerror="handleSuggestedImageError(this)">` : `<div class="image-fallback">Image unavailable</div>`}
      <div class="post-management-body suggested-post-body">
        <b>${esc(post.topic || "Suggested post")}</b>
        <span class="suggested-category">${esc(post.content_category || "Content idea")}</span>
        <p class="suggested-caption">${esc(shortCaption)}</p>
        <p class="suggested-potential"><b>AI reach potential:</b> ${esc(post.ai_reach_potential || "Unscored")}</p>
        <p class="suggested-reason">${esc(post.recommendation_reason || "")}</p>
        <div class="post-actions"><button type="button" class="secondary" onclick="previewSuggestedPost(${id})">Preview</button>${actions}</div>
      </div>
    </article>`;
  }).join("");
  const empty = state.suggestionsLoading
    ? `<div class="suggestion-empty"><span class="suggestion-spinner" aria-hidden="true"></span><b>Loading suggested posts…</b></div>`
    : state.suggestionsError
      ? ""
      : generation?.status === "running"
        ? `<div class="suggestion-empty">Your suggestions will appear here as soon as generation finishes.</div>`
        : `<div class="suggestion-empty"><b>No suggestions to show.</b><span>New suggestions will appear here when available.</span></div>`;
  $("app-content").innerHTML = `${pageHeader("Suggested Posts","Review and schedule suggested content")}
    ${generationMessage}${errorMessage}
    <section class="posts-page-toolbar suggested-post-toolbar">
      <div>
        ${["active","rejected","all"].map(filter => `<button class="${state.suggestionsFilter===filter?"active":""}" onclick="setSuggestionsFilter('${filter}')">${filter[0].toUpperCase()+filter.slice(1)}</button>`).join("")}
      </div>
    </section>
    <section class="posts-management-grid suggested-posts-grid">${cards || empty}</section>`;
}

function previewSuggestedPost(suggestionId) {
  const post = (state.suggestedPosts || []).find(item => Number(item.id) === Number(suggestionId));
  if (!post) return;
  const hashtags = (post.hashtags || []).map(tag => `#${esc(tag)}`).join(" ");
  const modal = document.createElement("div");
  modal.className = "detail-modal suggested-preview-modal";
  modal.innerHTML = `<div class="detail-backdrop" onclick="this.parentElement.remove()"></div><article class="detail-dialog"><button class="detail-close" aria-label="Close preview" onclick="this.closest('.detail-modal').remove()">×</button><div class="detail-dialog-grid">${post.image_url ? `<img src="${esc(post.image_url)}" alt="${esc(post.topic || "Suggested post")}">` : `<div class="image-fallback">Image unavailable</div>`}<div><h2>${esc(post.topic || "Suggested post")}</h2><span class="suggested-category">${esc(post.content_category || "Content idea")}</span><p>${esc(post.caption || "Caption unavailable")}</p>${hashtags ? `<p class="suggested-preview-hashtags">${hashtags}</p>` : ""}</div></div></article>`;
  document.body.appendChild(modal);
}

async function loadReelSuggestions() {
  if (!state.authenticated || state.reelsLoading) return;
  state.reelsLoading = true;
  if (state.route === "reels") renderReelSuggestions();
  try {
    const result = await api("/api/reel-suggestions");
    state.reelSuggestions = result.reels || [];
    state.reelProvider = result;
    if (result.batch && result.batch.status && result.batch.status !== "idle") {
      batchState.reels = result.batch;
      renderBatchProgress();
      if (result.batch.status === "running") scheduleBatchPolling();
    }
    state.reelsUpdatedAt = Date.now();
    _saveAccountSessionCache("reels", result);
  } catch (error) {
    console.error("Reel suggestions could not be loaded:", error);
  } finally {
    state.reelsLoading = false;
    if (state.route === "reels") renderReelSuggestions();
  }
}

// Warm dashboard sections in their display order without holding up routing.
async function loadDashboardProgressively() {
  if (!state.authenticated) return;
  try { await loadInsights(); } catch (error) { console.error("Instagram data could not be loaded:", error); }
  if (!state.authenticated) return;
  try { await loadDashboard(); } catch (error) { console.error("Trending technologies and daily drafts could not be loaded:", error); }
  if (!state.authenticated) return;
  try { await loadSuggestedPosts(true); } catch (error) { console.error("Daily drafts could not be loaded:", error); }
  if (!state.authenticated) return;
  try { await loadReelSuggestions(); } catch (error) { console.error("Reel suggestions could not be loaded:", error); }
  if (state.authenticated && state.route === "analytics") renderAnalytics();
}

function renderReelSuggestions() {
  const topics = state.dashboard?.trends || [];
  const provider = state.reelProvider || {};
  const instagramReels = (state.insights?.published_posts || [])
    .filter(media => ["VIDEO", "REELS"].includes(String(media.format || "").toUpperCase()))
    .slice(0, 24);
  const labels = {
    trend_discovered:"Queued", prompt_ready:"Queued", awaiting_video:"Processing",
    processing:"Processing", ready_for_review:"Pending Approval", approved:"Approved",
    rejected:"Rejected", scheduled:"Scheduled", publishing:"Publishing", published:"Published", failed:"Failed"
  };
  const cards = (state.reelSuggestions || []).map(reel => {
    const id = Number(reel.id), busy = state.reelsBusy.has(id);
    const video = reel.video_url
      ? `<video id="reel-video-${id}" class="reel-preview w-full h-full object-cover object-center" controls playsinline preload="none" poster="${esc(reel.thumbnail_url || "")}" src="${esc(reel.video_url)}"></video>`
      : `<div class="reel-video-placeholder">${reel.status === "failed" ? "Reel generation failed. Review the error below and retry when ready." : "Reel generation is in progress."}</div>`;
    let actions = "";
    if (reel.status === "processing" || reel.status === "trend_discovered") actions += `<span class="reel-processing">Working… this page will refresh automatically.</span>`;
    if (reel.status === "ready_for_review") {
      actions += `<button class="approve-action" ${busy?"disabled":""} onclick="reelAction(${id},'approve')">APPROVE &amp; SCHEDULE</button>`;
      actions += `<button class="reject-action" ${busy?"disabled":""} onclick="reelAction(${id},'reject')">REJECT</button>`;
    }
    if (reel.status === "scheduled" || (reel.status === "failed" && reel.linked_post_id)) {
      actions += `<button class="publish-action" ${busy?"disabled":""} onclick="publishReelNow(${id})">${busy?"Publishing…":"POST NOW"}</button>`;
      actions += `<button class="reject-action" ${busy?"disabled":""} onclick="reelAction(${id},'reject')">REJECT</button>`;
    }
    if (["failed","rejected","awaiting_video"].includes(reel.status) && !reel.linked_post_id) {
      actions += `<button class="secondary" ${busy?"disabled":""} onclick="reelAction(${id},'regenerate')">${busy?"Retrying…":"Regenerate Reel"}</button>`;
    }
    if (reel.status === "failed" && !reel.linked_post_id) {
      actions += `<button type="button" class="reject-action" ${busy?"disabled":""} onclick="deleteReel(${id})">Delete failed Reel</button>`;
    }
    actions += `<button type="button" class="reel-utility-action" ${reel.video_url ? `onclick="previewReel(${id})"` : "disabled"}>▶ Preview</button>`;
    actions += `<button type="button" class="reel-utility-action" ${reel.status === "ready_for_review" ? `onclick="toggleReelEdit(${id})"` : "disabled"}>Edit</button>`;
    if (reel.video_url) actions += `<a class="secondary" href="${esc(reel.video_url)}" download="trendpilot-reel-${id}.mp4">↓ Download MP4</a>`;
    const status = labels[reel.status] || reel.status;
    const card = `<article class="reel-card panel" data-reel-id="${id}">
      <div class="reel-card-media">${video}</div>
      <div class="reel-card-content">
        <h2 title="${esc(reel.topic)}">${esc(reel.topic)}</h2>
        <p class="reel-card-caption">${esc((reel.caption || "Caption unavailable").split(/(?<=[.!?])\s+/)[0].slice(0,140))}${(reel.caption || "").length > 140 ? "…" : ""}</p>
        ${(reel.caption || reel.hashtags?.length) ? `<details class="reel-full-caption"><summary>Full caption &amp; hashtags</summary><p>${esc(reel.caption || "Caption unavailable")}</p>${reel.hashtags?.length ? `<small>${reel.hashtags.map(tag=>`#${esc(tag)}`).join(" ")}</small>` : ""}</details>` : ""}
        <div class="reel-card-status"><span class="reel-status ${esc(reel.status)}">${esc(status)}</span></div>
        ${reel.scheduled_at?`<small class="reel-scheduled-at">Scheduled: ${esc(scheduledDateLabel(reel.scheduled_at))} ${esc(scheduledTimeLabel(reel.scheduled_at))}</small>`:""}
        <div class="reel-edit-fields" id="reel-edit-fields-${id}">
          <label class="reel-edit-label">Caption<textarea id="reel-caption-${id}" disabled onchange="saveReelText(${id})">${esc(reel.caption)}</textarea></label>
          <label class="reel-edit-label">Hashtags<input id="reel-tags-${id}" value="${esc((reel.hashtags||[]).map(tag=>`#${tag}`).join(" "))}" disabled onchange="saveReelText(${id})"></label>
          <button type="button" class="reel-save-action" onclick="saveReelText(${id})">Save changes</button>
        </div>
        ${reel.error?`<div class="reel-error">${esc(reel.error)}</div>`:""}
        <div class="reel-actions">${actions}</div>
      </div>
    </article>`;
    return {reel, card};
  });
  const sections = [
    {key:"waiting", title:"Waiting for Approval", items:[]},
    {key:"published", title:"Published", items:[]},
    {key:"rejected", title:"Rejected", items:[]}
  ];
  cards.forEach(item => {
    const {reel} = item;
    const section = reel.status === "rejected" ? sections[2] : reel.status === "published" ? sections[1] : sections[0];
    section.items.push(item);
  });
  const selectedSection = sections.find(section => section.key === state.reelStatusFilter) || sections[0];
  const filterButtons = sections.map(section => `<button type="button" class="reel-filter-button ${section.key === selectedSection.key ? "active" : ""}" aria-pressed="${section.key === selectedSection.key}" onclick="setReelStatusFilter('${section.key}')">${section.title}</button>`).join("");
  const filteredCards = selectedSection.items.map(item => item.card).join("");
  const reelLimit = Math.max(0, Number(provider.daily_target ?? 3));
  const reelCount = Math.max(0, Number(provider.daily_count ?? 0));
  const failedReelCount = (state.reelSuggestions || []).filter(reel => reel.status === "failed" && !reel.linked_post_id).length;
  const dailyReelMessage = reelLimit
    ? `${reelCount} of ${reelLimit} Reels generated today.`
    : "Daily Reel generation is disabled.";
  const empty = state.reelsLoading ? "Loading Reel suggestions…" : (provider.video_generation_available
    ? (reelCount >= reelLimit && reelLimit > 0
      ? `Daily limit reached (${reelLimit} Reels). It resets tomorrow. ${dailyReelMessage}`
      : `Use Generate Reels in the header to create a topic-specific Reel. ${dailyReelMessage}`)
    : (provider.video_generation_message || "Reel generation is not configured."));
  const instagramReelCards = instagramReels.map(reel => {
    const preview = reel.media_url
      ? `<video controls playsinline preload="none" poster="${esc(reel.thumbnail_url || reel.image_url || "")}" src="${esc(reel.media_url)}"></video>`
      : `<img src="${esc(reel.thumbnail_url || reel.image_url || "")}" alt="Instagram Reel" loading="lazy">`;
    const sourceLink = /^https:\/\//i.test(reel.permalink || "")
      ? `<a href="${esc(reel.permalink)}" target="_blank" rel="noopener noreferrer">Open on Instagram</a>`
      : "";
    return `<article class="reel-card panel"><div class="reel-card-media">${preview}</div><div class="reel-card-content"><h2>${esc(reel.caption || "Instagram Reel")}</h2><small>${esc(dateLabel(reel.published_at))}</small><div class="reel-actions">${sourceLink}</div></div></article>`;
  }).join("");
  $("app-content").innerHTML = `${pageHeader("Suggested Reels",`${dailyReelMessage} Local video output animates three or four generated FLUX images with FFmpeg, narration, subtitles, and audio; it is not AI-generated video.`)}${!provider.video_generation_available?`<div class="reel-provider-note"><b>Reel generation unavailable:</b> ${esc(empty)}</div>`:""}<section class="panel"><div class="section-head"><div><h2>Published Instagram Reels</h2><small>Reels and video media accessible to the connected account</small></div></div><section class="reel-suggestions-grid">${instagramReelCards || `<div class="reel-empty">${state.insightsLoading ? "Loading Instagram Reels…" : "No accessible Instagram Reels found."}</div>`}</section></section><div class="reel-status-filters" role="group" aria-label="Filter generated Reels by status">${filterButtons}${failedReelCount ? `<button type="button" class="reel-filter-button" onclick="clearFailedReels()">Clear all failed (${failedReelCount})</button>` : ""}</div><section class="reel-suggestions-grid">${filteredCards || `<div class="reel-empty panel">${cards.length ? `No Reels in ${selectedSection.title}.` : esc(empty)}</div>`}</section>`;
}

function setReelStatusFilter(filter) {
  if (!["waiting","published","rejected"].includes(filter)) return;
  state.reelStatusFilter = filter;
  renderReelSuggestions();
}

async function reelAction(id, action) {
  if (state.reelsBusy.has(id)) return;
  if (action === "reject" && !confirm("Reject this Reel? It will not be scheduled or published.")) return;
  state.reelsBusy.add(id); renderReelSuggestions();
  try {
    await api(`/api/reel-suggestions/${id}/${action}`, {method:"POST"});
    showToast(action === "approve" ? "Reel approved and added to the existing schedule." : action === "reject" ? "Reel rejected and archived." : action === "regenerate" ? "Reel regeneration started." : "Reel processing started.");
    await loadReelSuggestions();
  } catch (error) { alert(error.message); }
  finally { state.reelsBusy.delete(id); if (state.route==="reels") renderReelSuggestions(); }
}

function previewReel(id) {
  const video = document.getElementById(`reel-video-${id}`);
  if (!video) return;
  video.scrollIntoView({behavior: "smooth", block: "center"});
  video.play().catch(() => {});
}

function toggleReelEdit(id) {
  const fields = document.getElementById(`reel-edit-fields-${id}`);
  if (!fields) return;
  const editing = fields.classList.toggle("is-editing");
  fields.querySelectorAll("textarea,input").forEach(input => { input.disabled = !editing; });
}

async function saveReelText(id) {
  const caption = document.getElementById(`reel-caption-${id}`)?.value || "";
  const hashtags = (document.getElementById(`reel-tags-${id}`)?.value || "").split(/[ ,]+/).map(tag=>tag.replace(/^#/ ,"")).filter(Boolean);
  try {
    await api(`/api/reel-suggestions/${id}`, {method:"PATCH",body:JSON.stringify({caption,hashtags})});
    showToast("Reel caption and hashtags saved.");
    await loadReelSuggestions();
  } catch (error) { alert(error.message); }
}

async function scheduleReel(id) {
  const value = document.getElementById(`reel-time-${id}`)?.value;
  if (!value) return alert("Choose a date and time first.");
  try {
    const scheduled_at = new Date(value).toISOString();
    await api(`/api/reel-suggestions/${id}/schedule`, {method:"POST",body:JSON.stringify({scheduled_at})});
    showToast("Approved Reel scheduled. It will publish at the selected time.");
    await loadReelSuggestions();
  } catch (error) { alert(error.message); }
}

async function publishReelNow(id) {
  if (state.reelsBusy.has(id) || !confirm("Publish this approved Reel to Instagram now?")) return;
  state.reelsBusy.add(id);
  renderReelSuggestions();
  try {
    const result = await api(`/api/reel-suggestions/${id}/publish-now`, {method:"POST"});
    showToast(result.message || "Reel published successfully.");
    await loadReelSuggestions();
  } catch (error) { alert(error.message); }
  finally {
    state.reelsBusy.delete(id);
    if (state.route === "reels") renderReelSuggestions();
  }
}

async function deleteReel(id) {
  if (!confirm("Delete this failed Reel and its temporary media files? This cannot be undone.")) return;
  try { await api(`/api/reel-suggestions/${id}`, {method:"DELETE"}); showToast("Reel deleted."); await loadReelSuggestions(); }
  catch (error) { alert(error.message); }
}

async function clearFailedReels() {
  const count = (state.reelSuggestions || []).filter(reel => reel.status === "failed" && !reel.linked_post_id).length;
  if (!count || !confirm(`Delete all ${count} failed Reels and their temporary media files? This cannot be undone.`)) return;
  try {
    const result = await api("/api/reel-suggestions/failed", {method:"DELETE"});
    showToast(`${result.deleted} failed Reel${result.deleted === 1 ? "" : "s"} deleted.`);
    await loadReelSuggestions();
  } catch (error) { alert(error.message); }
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
  if (state.postsBusy.has(postId)) return;
  state.postsBusy.add(postId);
  state.postActionLabels.set(postId, "Approving");
  if (state.route === "posts") renderPosts();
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
    showToast(result.message || (result.status === "scheduled" ? "Post approved and scheduled." : "Post approved."));
  } catch (error) {
    const post = (state.dashboard?.posts || []).find(item => item.id === postId);
    if (post) post.error = error.message;
    renderPosts();
    showToast(`Approval failed: ${error.message}`);
  } finally {
    state.postsBusy.delete(postId);
    state.postActionLabels.delete(postId);
    if (state.route === "posts") renderPosts();
  }
}

async function regenerateDraft(postId) {
  if (state.postsBusy.has(postId)) return;
  if (!confirm("Generate a new caption, hashtags, and image for this draft?")) return;
  state.postsBusy.add(postId);
  state.postActionLabels.set(postId, "Generating caption and image");
  if (state.route==="posts") renderPosts();
  try {
    await api(`/api/posts/${postId}/regenerate`, {method:"POST"});
    state.dashboard = await api("/api/dashboard");
    if (state.route==="posts") renderPosts();
    showToast("Draft content regenerated.");
  } catch (error) {
    alert(error.message);
    state.dashboard = await api("/api/dashboard");
    if (state.route==="posts") renderPosts();
  } finally {
    state.postsBusy.delete(postId);
    state.postActionLabels.delete(postId);
    if (state.route==="posts") renderPosts();
  }
}

async function publishLocalPost(postId) {
  if (state.postsBusy.has(postId)) return;
  if (!confirm("Publish this post to Instagram now?")) return;
  state.postsBusy.add(postId);
  state.postActionLabels.set(postId, "Publishing");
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
    state.postActionLabels.delete(postId);
    if (state.route === "posts") renderPosts();
  }
}

async function deleteInstagramPost(postId) {
  const selectedId = String(postId);
  const post = postsWithInstagramMedia().find(item => String(item.id) === selectedId);
  if (!post || post.status !== "published") return;
  if (state.postsBusy.has(post.id)) return;
  if (!post.instagram_id) {
    alert("This post has no Instagram media ID. Nothing was deleted.");
    return;
  }
  if (!confirm("Are you sure you want to delete this post from Instagram and TrendPilot AI? This action cannot be undone.")) return;
  state.postsBusy.add(post.id);
  if (state.route === "posts") renderPosts();
  try {
    const result = await api(`/api/posts/${encodeURIComponent(selectedId)}/instagram`, {method:"DELETE"});
    if (state.dashboard) {
      state.dashboard.posts = (state.dashboard.posts || []).filter(item =>
        String(item.id) !== selectedId && String(item.instagram_id || "") !== String(post.instagram_id)
      );
    }
    if (state.insights) {
      state.insights.published_posts = (state.insights.published_posts || []).filter(item =>
        String(item.instagram_id || "") !== String(post.instagram_id)
      );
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
    alert(`Instagram deletion failed: ${error.message}`);
  } finally {
    state.postsBusy.delete(post.id);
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
  if (state.postsBusy.has(postId)) return;
  if (!confirm("Are you sure you want to reject this post?")) return;
  state.postsBusy.add(postId);
  state.postActionLabels.set(postId, "Rejecting");
  if (state.route === "calendar") renderCalendar();
  else if (state.route === "posts") renderPosts();
  try {
    await api(`/api/posts/${postId}/reject`, {method:"POST"});
    state.dashboard = await api("/api/dashboard");
    if (state.route === "calendar") await loadCalendarPosts();
    else if (state.route === "posts") renderPosts();
    showToast("Post rejected and saved.");
  } catch (error) {
    showToast(`Rejection failed: ${error.message}`);
  } finally {
    state.postsBusy.delete(postId);
    state.postActionLabels.delete(postId);
    if (state.route === "calendar") renderCalendar();
    else if (state.route === "posts") renderPosts();
  }
}

async function publishCalendarPost(postId) {
  if (state.calendarBusy.has(postId)) return;
  if (!confirm("Publish this post to Instagram now?")) return;
  state.calendarBusy.add(postId);
  renderCalendar();
  try {
    let result;
    try {
      result = await api(`/api/posts/${postId}/publish-now`, {method:"POST"});
    } catch (error) {
      try {
        await loadCalendarPosts(true);
      } catch (refreshError) {
        console.error("Could not refresh calendar after a publishing error.", refreshError);
      }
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

async function rejectCalendarReel(postId, reelId) {
  if (!confirm("Reject this scheduled Reel? It will be removed from the calendar and will not publish.")) return;
  state.calendarBusy.add(postId);
  renderCalendar();
  try {
    await api(`/api/reel-suggestions/${reelId}/reject`, {method:"POST"});
    state.dashboard = await api("/api/dashboard");
    showToast("Reel rejected and removed from the schedule.");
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
  if (!["dashboard","calendar","trends","analytics","insights","posts","suggested","reels"].includes(state.route)) state.route = "dashboard";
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
  if (["dashboard", "trends", "posts"].includes(state.route) &&
      Date.now() - state.dashboardUpdatedAt > CACHE_BACKGROUND_REFRESH_AFTER_MS) {
    void loadDashboard().catch(error => console.error("Background dashboard refresh failed:", error));
  }
  if (state.route === "suggested") {
    const hasCachedSuggestions = _restoreAccountSessionCache("suggested");
    renderSuggestedPosts();
    if (!state.suggestionsUpdatedAt || Date.now() - state.suggestionsUpdatedAt > CACHE_BACKGROUND_REFRESH_AFTER_MS) {
      loadSuggestedPosts(hasCachedSuggestions || !!state.suggestionsUpdatedAt);
    }
  }
  if (state.route === "reels") {
    _restoreAccountSessionCache("reels");
    renderReelSuggestions();
    if (!state.reelsUpdatedAt || Date.now() - state.reelsUpdatedAt > CACHE_BACKGROUND_REFRESH_AFTER_MS) {
      loadReelSuggestions();
    }
  }
  window.scrollTo({top:0,behavior:"smooth"});
}

// --------------------------------------------------
// SESSION-STORAGE STALE-WHILE-REVALIDATE CACHE
// Persists the last dashboard and insights responses across navigations so
// the page can render immediately on reload before the network responds.
// --------------------------------------------------

const INSIGHTS_CACHE_KEY_PREFIX = "tp_insights_v1_";
const ACCOUNT_CACHE_KEY_PREFIX = "tp_account_data_v1_";
const SESSION_CACHE_MAX_AGE_MS = 5 * 60 * 1000; // 5 minutes
const CACHE_BACKGROUND_REFRESH_AFTER_MS = 60 * 1000;

function _accountSessionCacheKey(kind) {
  return ACCOUNT_CACHE_KEY_PREFIX + String(state.activeAccountId || "default") + "_" + kind;
}

function _saveAccountSessionCache(kind, data) {
  try { sessionStorage.setItem(_accountSessionCacheKey(kind), JSON.stringify({ts:Date.now(),data})); } catch {}
}

function _restoreAccountSessionCache(kind) {
  try {
    const raw = sessionStorage.getItem(_accountSessionCacheKey(kind));
    if (!raw) return false;
    const {ts,data} = JSON.parse(raw);
    if (!data || Date.now() - ts > SESSION_CACHE_MAX_AGE_MS) return false;
    if (kind === "suggested") {
      state.suggestedPosts = data.suggestions || [];
      state.suggestionsGeneration = data.generation || null;
      state.suggestionsError = "";
      state.suggestionsUpdatedAt = ts;
    } else if (kind === "reels") {
      state.reelSuggestions = data.reels || [];
      state.reelProvider = data;
      state.reelsUpdatedAt = ts;
    }
    return true;
  } catch { return false; }
}

function _saveDashboardSessionCache(data) {
  try {
    sessionStorage.setItem(_accountSessionCacheKey("dashboard"), JSON.stringify({ ts: Date.now(), data }));
  } catch {}
}

function _restoreDashboardSessionCache() {
  try {
    const raw = sessionStorage.getItem(_accountSessionCacheKey("dashboard"));
    if (!raw) return;
    const { ts, data } = JSON.parse(raw);
    if (!data || Date.now() - ts > SESSION_CACHE_MAX_AGE_MS) return;
    state.dashboard = data;
    state.dashboardUpdatedAt = ts;
  } catch {}
}

function _saveInsightsSessionCache(data) {
  try {
    sessionStorage.setItem(
      INSIGHTS_CACHE_KEY_PREFIX + state.insightsDays,
      JSON.stringify({ ts: Date.now(), data })
    );
  } catch {}
}

function _restoreInsightsSessionCache() {
  try {
    const raw = sessionStorage.getItem(INSIGHTS_CACHE_KEY_PREFIX + state.insightsDays);
    if (!raw) return;
    const { ts, data } = JSON.parse(raw);
    if (!data || Date.now() - ts > SESSION_CACHE_MAX_AGE_MS) return;
    state.insights = data;
    setConnection(state.insights);
  } catch {}
}

window.addEventListener("hashchange", renderRoute);
window.addEventListener("load", async () => {
  $("instagram-login-button").addEventListener("click", async () => {
    const button = $("instagram-login-button");
    button.disabled = true;
    try {
      const {url} = await api("/api/auth/instagram-start");
      if (!url) throw new Error("Could not determine the Instagram sign-in URL.");
      window.location.assign(url);
    } catch (error) {
      showLogin(error.message || "Could not start Instagram sign-in. Please retry.");
      button.disabled = false;
    }
  });
  $("logout-button").addEventListener("click", logout);
  if (!await initializeAuth()) return;
  if (!location.hash) location.hash = "#dashboard";

  // Restore any previously cached dashboard data immediately so the page
  // renders without waiting for the network round-trip.
  _restoreDashboardSessionCache();
  _restoreInsightsSessionCache();

  // Show the route immediately with whatever data is already in state.
  await renderRoute();

  // Fetch dashboard and insights in parallel — do not block one on the other.
  void loadDashboardProgressively();
});

setInterval(async () => {
  if (!state.authenticated) return;
  try {
    await loadDashboard();
    if (state.route === "trends") renderTrends();
    if (state.route === "dashboard") renderDashboard();
    if (state.route === "reels") loadReelSuggestions();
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

setInterval(async () => {
  if (!state.authenticated || state.route !== "posts") return;
  try {
    await loadDashboard();
  } catch (error) {
    console.error("Automatic post status refresh failed:", error);
  }
}, 5000);

setInterval(() => {
  if (state.authenticated && state.route === "reels" &&
      (state.reelSuggestions || []).some(reel => ["trend_discovered", "processing"].includes(reel.status))) {
    loadReelSuggestions();
  }
}, 5000);
