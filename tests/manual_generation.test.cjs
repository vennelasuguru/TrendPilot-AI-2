const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const root = path.join(__dirname, "..");
const html = fs.readFileSync(path.join(root, "frontend/static/index.html"), "utf8");
const js = fs.readFileSync(path.join(root, "frontend/static/app.js"), "utf8");
const css = fs.readFileSync(path.join(root, "frontend/static/style.css"), "utf8");

test("shared global header has both manual generation buttons and retains account controls", () => {
  const header = html.match(/<header class="topbar">([\s\S]*?)<\/header>/)?.[1] || "";
  assert.match(header, /id="generate-posts-button"[^>]*onclick="generatePostsManually/);
  assert.match(header, /id="generate-reels-button"[^>]*onclick="generateReelsManually/);
  assert.doesNotMatch(header, /global-search|Search posts/);
  assert.match(header, /id="connection-label"/);
  assert.match(header, /id="logout-button"/);
  assert.match(css, /\.global-generation-actions/);
});

test("manual controls use independent endpoints and reject accidental duplicate clicks", () => {
  assert.match(js, /window\.generatePostsManually = button => runManualGeneration\("posts", button\)/);
  assert.match(js, /window\.generateReelsManually = button => runManualGeneration\("reels", button\)/);
  assert.match(js, /"\/api\/posts\/generate-extra", \{method:"POST"\}/);
  assert.match(js, /"\/api\/reel-suggestions\/generate", \{method:"POST", body:"\{\}"\}/);
  assert.match(js, /if \(!state\.authenticated \|\| flag \|\| !button \|\| button\.disabled\) return/);
  assert.doesNotMatch(js, /generatePostsManually\(\)|generateReelsManually\(\)/);
});

test("navigation and refresh loaders only read generation data", () => {
  assert.match(js, /async function loadSuggestedPosts[\s\S]*?api\("\/api\/suggested-posts"\)/);
  assert.match(js, /async function loadReelSuggestions[\s\S]*?api\("\/api\/reel-suggestions"\)/);
  const route = js.match(/async function renderRoute\(\)[\s\S]*?(?=\/\/ --------------------------------------------------)/)?.[0] || "";
  assert.doesNotMatch(route, /suggested-posts\/generate|reel-suggestions\/generate|generate-extra/);
});
