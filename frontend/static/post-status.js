(function (root) {
  const filters = Object.freeze([
    "all",
    "pending_approval",
    "scheduled",
    "published",
    "rejected",
  ]);
  const labels = Object.freeze({
    all: "All",
    pending_approval: "Pending Approval",
    approved: "Approved",
    scheduled: "Scheduled",
    approving: "Approving",
    rejecting: "Rejecting",
    generating: "Generating",
    caption_generation: "Caption generation",
    image_generation: "Image generation",
    publishing: "Publishing",
    published: "Published",
    failed: "Failed",
    rejected: "Rejected",
  });
  const publishingFailure = /(?:instagram|meta).{0,60}(?:media creation|media publishing|publishing|publish).{0,40}(?:failed|failure|error)|(?:media creation|media publishing|instagram publishing).{0,40}(?:failed|failure|error)/i;
  const isFailed = (post) => post?.status === "failed" ||
    publishingFailure.test(String(post?.error || ""));
  const filter = (posts, selected) => {
    const visible = (posts || []).filter((post) => !isFailed(post));
    return selected === "all" ? visible : visible.filter((post) => post.status === selected);
  };

  const api = Object.freeze({ filters, labels, filter, isFailed });
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.TrendPilotPostStatus = api;
})(typeof window !== "undefined" ? window : globalThis);
