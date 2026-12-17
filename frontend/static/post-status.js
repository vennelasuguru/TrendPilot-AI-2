(function (root) {
  const filters = Object.freeze([
    "all",
    "pending_approval",
    "approved",
    "scheduled",
    "publishing",
    "published",
    "failed",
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
  const filter = (posts, selected) =>
    selected === "all" ? posts : posts.filter((post) => post.status === selected);

  const api = Object.freeze({ filters, labels, filter });
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.TrendPilotPostStatus = api;
})(typeof window !== "undefined" ? window : globalThis);
