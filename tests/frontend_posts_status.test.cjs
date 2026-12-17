const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const status = require("../frontend/static/post-status.js");
const appJs = fs.readFileSync(path.join(__dirname, "../frontend/static/app.js"), "utf8");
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
  assert.match(appJs, /const showStatusBadge = !busy/);
  assert.match(appJs, /instagram_permalink:\s*media\.permalink/);
  assert.match(appJs, /instagram_id:\s*instagramId/);
  assert.match(appJs, /status:\s*local\?\.status\s*\|\|\s*"published"/);
  assert.match(appJs, /Regenerate image and caption/);
  assert.match(appJs, /state\.postsBusy\.has\(postId\)/);
});

test("saved published cards have Delete, while remote-only media does not", () => {
  assert.match(appJs, /else if \(p\.status===\"published\" && !String\(p\.id\)\.startsWith\(\"instagram-\"\)\) actions=`<button class=\"delete-instagram-action\"/);
  assert.match(appJs, /View on Instagram/);
  assert.match(appJs, /Are you sure you want to delete this post from Instagram and TrendPilot AI\? This action cannot be undone\./);
  assert.match(appJs, /api\(`\/api\/posts\/\$\{encodeURIComponent\(selectedId\)\}\/instagram`/);
  assert.match(appJs, /Instagram deletion failed: \$\{error\.message\}/);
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
