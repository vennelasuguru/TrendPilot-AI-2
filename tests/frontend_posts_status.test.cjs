const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const status = require("../frontend/static/post-status.js");
const appJs = fs.readFileSync(path.join(__dirname, "../frontend/static/app.js"), "utf8");
const styleCss = fs.readFileSync(path.join(__dirname, "../frontend/static/style.css"), "utf8");
const indexHtml = fs.readFileSync(path.join(__dirname, "../frontend/static/index.html"), "utf8");

test("Posts keeps only the requested filters", () => {
  assert.deepEqual(status.filters, [
    "all", "pending_approval", "scheduled", "published", "rejected",
  ]);
  assert.equal(status.labels.pending_approval, "Pending Approval");
  assert.equal(status.labels.scheduled, "Scheduled");
  assert.equal(status.labels.published, "Published");
  assert.equal(status.labels.rejected, "Rejected");
  assert.equal(status.filters.includes("approved"), false);
  assert.equal(status.filters.includes("publishing"), false);
  assert.equal(status.filters.includes("failed"), false);
});

test("failed and Instagram-publish-error posts are hidden by every remaining filter", () => {
  const posts = [
    { id: 1, status: "pending_approval" },
    { id: 2, status: "approved" },
    { id: 3, status: "scheduled" },
    { id: 4, status: "publishing" },
    { id: 5, status: "published", instagram_id: "existing-media-id" },
    { id: 6, status: "failed" },
    { id: 7, status: "scheduled", error: "Instagram media creation failed (400)" },
    { id: 8, status: "published", error: "Instagram media publishing failed (400)" },
    { id: 9, status: "rejected" },
  ];
  const visibleIds = [1, 2, 3, 4, 5, 9];
  for (const filter of status.filters) {
    const result = status.filter(posts, filter);
    assert.deepEqual(result.map((post) => post.id), filter === "all"
      ? visibleIds
      : visibleIds.filter((id) => posts.find((post) => post.id === id).status === filter));
  }
});

test("missing and unknown statuses are not defaulted to Pending Approval", () => {
  const posts = [{ id: 1 }, { id: 2, status: "legacy_unknown" }];
  assert.deepEqual(status.filter(posts, "pending_approval"), []);
  assert.deepEqual(status.filter(posts, "all"), posts);
});

test("Posts page loads and uses the shared status filter", () => {
  assert.match(indexHtml, /post-status\.js[^\n]*<\/script>[\s\S]*app\.js/);
  assert.match(appJs, /statusFilters\.filter\(posts, state\.postsFilter\)/);
  assert.match(appJs, /const visibleStatus = busy \? \(state\.postActionLabels\.get\(p\.id\) \|\| "Processing"\) : status/);
  assert.match(appJs, /\$\{busy\?statusBadge:""\}/);
  assert.match(appJs, /instagram_permalink:\s*media\.permalink/);
  assert.match(appJs, /instagram_id:\s*instagramId/);
  assert.match(appJs, /status:\s*local\?\.status\s*\|\|\s*"published"/);
  assert.match(appJs, /Regenerate image and caption/);
  assert.match(appJs, /state\.postsBusy\.has\(postId\)/);
});

test("saved published cards have Delete, while remote-only media does not", () => {
  assert.match(appJs, /else if \(p\.status==="published" && !String\(p\.id\)\.startsWith\("instagram-"\)\) actions\+=`<button class="delete-instagram-action"/);
  assert.match(appJs, /View on Instagram/);
  assert.match(appJs, /Are you sure you want to delete this post from Instagram and TrendPilot AI\? This action cannot be undone\./);
  assert.match(appJs, /api\(`\/api\/posts\/\$\{encodeURIComponent\(selectedId\)\}\/instagram`/);
  assert.match(appJs, /Instagram deletion failed: \$\{error\.message\}/);
});

test("Posts preview binds each backend post's image, topic, full caption, and hashtags", () => {
  const postsWithInstagramMedia = appJs.match(/function postsWithInstagramMedia\(\) \{[\s\S]*?\n\}/);
  const previewPost = appJs.match(/function previewPost\(postId\) \{[\s\S]*?\n\}/);
  assert.ok(postsWithInstagramMedia);
  assert.ok(previewPost);

  const rendered = [];
  const posts = [
    {id:1,topic:"First topic",caption:"First full description.\nIncludes more detail.",hashtags:["AI","Research"],image_url:"/media/first.jpg",status:"pending_approval"},
    {id:2,topic:"Second topic",caption:"Second post has its own complete description.",hashtags:'["Cloud","Data"]',image_url:"/media/second.jpg",status:"scheduled"},
    {id:3,instagram_id:"ig-3",topic:"Saved local topic",caption:"Saved local description.",hashtags:["Local"],image_url:"/media/local.jpg",status:"published"},
  ];
  const context = {
    state:{dashboard:{posts},insights:{published_posts:[{
      instagram_id:"ig-3",caption:"Instagram full description #Remote",image_url:"/media/remote.jpg",
    }]}},
    document:{createElement:()=>({}),body:{appendChild:modal=>rendered.push(modal)}},
    esc:value=>String(value??"").replace(/[&<>"']/g,char=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[char])),
    dateLabel:()=>"Date",timeLabel:()=>"Time",scheduledDateLabel:()=>"Date",scheduledTimeLabel:()=>"Time",
  };
  vm.runInNewContext(`${postsWithInstagramMedia[0]}\n${previewPost[0]}\npreviewPost(1); previewPost(2); previewPost(3);`, context);

  assert.equal(rendered.length, 3);
  assert.match(rendered[0].innerHTML, /src="\/media\/first\.jpg"[\s\S]*?class="post-preview-copy"/);
  assert.match(rendered[0].innerHTML, /class="image-fallback" hidden>Image unavailable/);
  assert.match(styleCss, /\.post-preview-grid>\.image-fallback\[hidden\]\{display:none\}/);
  assert.match(rendered[0].innerHTML, /<h2>First topic<\/h2>/);
  assert.match(rendered[0].innerHTML, /First full description\.\nIncludes more detail\./);
  assert.match(rendered[0].innerHTML, /#AI #Research/);
  assert.match(rendered[1].innerHTML, /src="\/media\/second\.jpg"[\s\S]*?<h2>Second topic<\/h2>/);
  assert.match(rendered[1].innerHTML, /Second post has its own complete description\./);
  assert.match(rendered[1].innerHTML, /#Cloud #Data/);
  assert.match(rendered[2].innerHTML, /src="\/media\/remote\.jpg"[\s\S]*?<h2>Saved local topic<\/h2>/);
  assert.match(rendered[2].innerHTML, /Instagram full description #Remote/);
  assert.match(rendered[2].innerHTML, /#Local #Remote/);
});

test("all five data sections render cached data before background refreshes", () => {
  assert.match(appJs, /_restoreDashboardSessionCache\(\);[\s\S]*?await renderRoute\(\);[\s\S]*?loadDashboard\(\)/);
  assert.match(appJs, /if \(state\.route === "trends"\) renderTrends\(\)/);
  assert.match(appJs, /if \(state\.route === "posts"\) renderPosts\(\)/);
  assert.match(appJs, /const hasCachedSuggestions = _restoreAccountSessionCache\("suggested"\)/);
  assert.match(appJs, /loadSuggestedPosts\(hasCachedSuggestions \|\| !!state\.suggestionsUpdatedAt\)/);
  assert.match(appJs, /_restoreAccountSessionCache\("reels"\);\s*renderReelSuggestions\(\);[\s\S]*?loadReelSuggestions\(\)/);
  assert.match(appJs, /sessionStorage\.setItem\(_accountSessionCacheKey\("dashboard"\)/);
  assert.match(appJs, /function _accountSessionCacheKey\(kind\)[\s\S]*?state\.activeAccountId/);
  assert.match(appJs, /CACHE_BACKGROUND_REFRESH_AFTER_MS = 60 \* 1000/);
  assert.match(appJs, /if \(\["dashboard", "trends", "posts"\]\.includes\(state\.route\)[\s\S]*?void loadDashboard\(\)/);
  assert.match(appJs, /Date\.now\(\) - state\.suggestionsUpdatedAt > CACHE_BACKGROUND_REFRESH_AFTER_MS/);
  assert.match(appJs, /Date\.now\(\) - state\.reelsUpdatedAt > CACHE_BACKGROUND_REFRESH_AFTER_MS/);
  assert.match(appJs, /top-post-body[\s\S]*?loading="lazy" decoding="async"/);
  assert.match(appJs, /class="recent-post"[\s\S]*?loading="lazy" decoding="async"/);
  assert.match(appJs, /reel-preview[\s\S]*?preload="none"/);
});

test("dashboard sections load progressively in order without blocking navigation", () => {
  const progressiveLoad = appJs.match(/async function loadDashboardProgressively\(\) \{[\s\S]*?\n\}/);
  assert.ok(progressiveLoad);
  const stages = ["loadInsights()", "loadDashboard()", "loadSuggestedPosts(true)", "loadReelSuggestions()"];
  let previousIndex = -1;
  for (const stage of stages) {
    const stageIndex = progressiveLoad[0].indexOf(`await ${stage}`);
    assert.ok(stageIndex > previousIndex, `${stage} follows the prior section`);
    previousIndex = stageIndex;
  }
  assert.match(appJs, /void loadDashboardProgressively\(\)/);
  assert.match(appJs, /if \(state\.route === "reels"\) renderReelSuggestions\(\)/);
});

test("caption display prints each caption and hashtag entry once", () => {
  const declaration = appJs.match(/function postCaption\(post\) \{[\s\S]*?\n\}/);
  assert.ok(declaration, "postCaption display helper exists");
  const postCaption = vm.runInNewContext(`(${declaration[0]})`);
  assert.equal(
    postCaption({
      caption: "Build smarter #AI #ai\n#Tech",
      hashtags: ["AI", "Tech", "Growth", "growth"],
    }),
    "Build smarter #AI\n#Tech\n\n#Growth",
  );
});

test("Trending Topics renders real summaries and offers a guarded draft action", () => {
  assert.match(appJs, /Generate draft/);
  assert.match(appJs, /generatePostFromTrend\(\$\{Number\(t\.id\)\}\)/);
  assert.match(appJs, /\/api\/trends\/\$\{id\}\/generate-post/);
  assert.match(appJs, /state\.trendsBusy\.has\(id\)/);
  assert.match(appJs, /Article summary/);
});

test("Reel UI accurately describes local image animation and allows retries", () => {
  assert.match(appJs, /it is not AI-generated video/);
  assert.match(appJs, /Regenerate Reel/);
  assert.match(appJs, /reelAction\(\$\{id\},'regenerate'\)/);
});

test("Dashboard surfaces technology-generation and trend-refresh status errors", () => {
  assert.match(appJs, /Technology draft generation running/);
  assert.match(appJs, /Technology draft generation \$\{dailyRun\.status\}/);
  assert.match(appJs, /Technology trend refresh failed/);
  assert.match(appJs, /trendDiscovery\.error/);
});
