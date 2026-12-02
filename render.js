// Prints the HTML of a page after its scripts have run.
// Used by agents.py for brokerage rosters that load agents with JavaScript.
// Usage: node render.js <url>
const { chromium } = require('playwright');

(async () => {
  const url = process.argv[2];
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({
      userAgent: 'Mozilla/5.0 (compatible; AgentContactFinder/1.0)',
    });
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
    try {
      await page.waitForLoadState('networkidle', { timeout: 10000 });
    } catch (e) { /* some pages never go idle; use what has loaded */ }
    // Scroll a few times so lazy-loaded rosters render more cards.
    for (let i = 0; i < 4; i++) {
      await page.mouse.wheel(0, 4000);
      await page.waitForTimeout(800);
    }
    process.stdout.write(await page.content());
  } finally {
    await browser.close();
  }
})().catch((e) => {
  process.stderr.write(String(e));
  process.exit(1);
});
