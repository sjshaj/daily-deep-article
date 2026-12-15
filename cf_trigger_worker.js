export default {
  async scheduled(event, env, ctx) {
    const url = `https://api.github.com/repos/${env.GITHUB_OWNER}/${env.GITHUB_REPO}/actions/workflows/daily_article.yml/dispatches`;
    const headers = {
      "Accept": "application/vnd.github+json",
      "Authorization": `Bearer ${env.GITHUB_PAT}`,
      "User-Agent": "cf-cron-trigger",
    };

    for (let attempt = 1; attempt <= 2; attempt++) {
      try {
        const resp = await fetch(url, {
          method: "POST",
          headers,
          body: JSON.stringify({ ref: "main" }),
        });
        if (resp.ok) return;
        console.error(`Attempt ${attempt} failed:`, resp.status, await resp.text());
      } catch (err) {
        console.error(`Attempt ${attempt} error:`, err);
      }
      if (attempt < 2) {
        await new Promise((r) => setTimeout(r, 3000));
      }
    }
  },
};
