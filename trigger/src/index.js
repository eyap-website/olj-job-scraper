// Cloudflare Worker that starts the GitHub "Job alerts" workflow on a schedule.
// GitHub's own cron is unreliable for this repo; Cloudflare Cron Triggers fire on time.
//
// Needs:
//   GITHUB_REPO  (var, wrangler.toml)  e.g. "owner/olj-job-scraper"
//   GITHUB_TOKEN (secret)              fine-grained token, this repo only, Actions: Read and write

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(startWorkflow(env));
  },
};

async function startWorkflow(env) {
  const url = `https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/job-alerts.yml/dispatches`;
  const res = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "olj-job-alerts-trigger",
    },
    body: JSON.stringify({ ref: "main" }),
  });
  if (res.status !== 204) {
    // Shows up in the Worker's logs in the Cloudflare dashboard.
    throw new Error(`GitHub workflow dispatch failed: ${res.status} ${await res.text()}`);
  }
  console.log("Job alerts workflow started");
}
