const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const status = require("../frontend/static/post-status.js");
const appJs = fs.readFileSync(path.join(__dirname, "../frontend/static/app.js"), "utf8");
const indexHtml = fs.readFileSync(path.join(__dirname, "../frontend/static/index.html"), "utf8");

test("Posts filters cover all backend post statuses", () => {
  assert.deepEqual(status.filters, [
    "all", "pending_approval", "approved", "scheduled", "publishing",
    "published", "failed", "rejected",
  ]);
  assert.equal(status.labels.pending_approval, "Pending Approval");
  assert.equal(status.labels.approved, "Approved");
  assert.equal(status.labels.scheduled, "Scheduled");
  assert.equal(status.labels.published, "Published");
  assert.equal(status.labels.rejected, "Rejected");
});

test("status filters match backend values exactly", () => {
  const posts = [
    { id: 1, status: "pending_approval" },
    { id: 2, status: "approved" },
    { id: 3, status: "scheduled" },
    { id: 4, status: "publishing" },
    { id: 5, status: "published", instagram_id: "existing-media-id" },
    { id: 6, status: "failed" },
    { id: 7, status: "rejected" },
  ];
  for (const filter of status.filters.slice(1)) {
    assert.deepEqual(status.filter(posts, filter), posts.filter((post) => post.status === filter));
  }
  assert.equal(status.filter(posts, "all"), posts);
});

test("missing and unknown statuses are not defaulted to Pending Approval", () => {
  const posts = [{ id: 1 }, { id: 2, status: "legacy_unknown" }];
  assert.deepEqual(status.filter(posts, "pending_approval"), []);
  assert.equal(status.filter(posts, "all"), posts);
});

test("Posts page loads and uses the shared status filter", () => {
  assert.match(indexHtml, /post-status\.js[^\n]*<\/script>[\s\S]*app\.js/);
  assert.match(appJs, /statusFilters\.filter\(posts, state\.postsFilter\)/);
  assert.match(appJs, /const showStatusBadge = !busy/);
  assert.match(appJs, /instagram_permalink:\s*media\.permalink/);
  assert.match(appJs, /instagram_id:\s*instagramId/);
  assert.match(appJs, /Regenerate image and caption/);
  assert.match(appJs, /state\.postsBusy\.has\(postId\)/);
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
