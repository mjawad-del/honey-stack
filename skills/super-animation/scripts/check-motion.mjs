import assert from "node:assert/strict";

// Pass a launched Playwright browser. A separate page owns the virtual clock.
export async function checkWorkspaceMotion(browser, url = new URL("../assets/workspace-demo.html", import.meta.url)) {
  const page = await browser.newPage({ viewport: { width: 1280, height: 850 }, reducedMotion: "no-preference", colorScheme: "dark" });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.setDefaultTimeout(10000);
  try {
    await page.clock.install();
    await page.clock.pauseAt(new Date(Date.now() + 10000));
    await page.goto(new URL("#overview/summary", url).href);
    const appearance = () => page.locator("html").getAttribute("data-appearance");
    assert.equal(await appearance(), "light", "A first visit should use Light even on a dark system");
    assert(await page.locator('#appearance input[value="light"]').isChecked(), "Light should be selected");
    await page.evaluate(() => document.fonts.ready);
    // Align the first click with the virtual clock's 16 ms frame boundary.
    const phase = await page.evaluate(() => performance.now() % 16);
    await page.clock.runFor(16 - phase);
    const click = selector => page.locator(selector).evaluate(button => button.click());

    // Normalize both edges separately. Horizontal tabs have unequal widths.
    async function sample(group, destination, vertical) {
      const read = () => page.locator(group + " .pill path").evaluate(path => {
        const r = path.getBoundingClientRect();
        return { top: r.top, bottom: r.bottom, left: r.left, right: r.right };
      });
      const from = await read();
      await click(destination);
      await page.clock.runFor(160);
      const middle = await read();
      await page.clock.runFor(416);
      const to = await read();
      const progress = edge => (middle[edge] - from[edge]) / (to[edge] - from[edge]);
      return vertical ? [progress("bottom"), progress("top")] : [progress("right"), progress("left")];
    }
    const tabs = await sample(".tabs", "#tab-pulse", false);
    const rail = await sample("nav", "nav [data-page=components]", true);

    for (const [lead, trail] of [tabs, rail]) {
      assert(Math.abs(lead - (1 - (1 - 160 / 360) ** 4)) < .01, "Leading edge timing");
      assert(Math.abs(trail - 8 * (160 / 550) ** 4) < .01, "Trailing edge timing");
    }

    await click("#tab-records");
    const retained = await page.evaluate(() => {
      const field = document.querySelector("#search");
      document.querySelector("#tab-records").click();
      return field.isConnected;
    });
    assert(retained, "Reselecting the active tab replaced the form");
    await click('[popovertarget="facet-pop"]');
    await page.waitForFunction(() => document.querySelector("#facet-pop:popover-open")?.style.left, null, { polling: 30 });
    const surfaces = await page.locator("#facet-pop").evaluate(panel => {
      const styles = [getComputedStyle(panel)];
      if (CSS.supports("appearance: base-select") && CSS.supports("selector(::picker(select))")) {
        styles.push(getComputedStyle(panel.querySelector("select"), "::picker(select)"));
      }
      return styles.map(style => [style.backgroundColor, style.backgroundImage, style.backdropFilter]);
    });
    for (const surface of surfaces) {
      assert.deepEqual(surface, ["rgb(255, 255, 255)", "none", "none"], "Light menus should be solid white");
    }
    const offset = await page.evaluate(() => {
      const panel = document.querySelector("#facet-pop");
      const trigger = document.querySelector('[popovertarget="facet-pop"]').getBoundingClientRect();
      return panel.offsetLeft + parseFloat(getComputedStyle(panel).transformOrigin) - trigger.left - trigger.width / 2;
    });
    assert(Math.abs(offset) < 1, "Filter motion lost its anchor");
    const reopened = await page.evaluate(() => {
      if (!CSS.supports("overlay: auto")) return true;
      const panel = document.querySelector("#facet-pop");
      const spring = panel.getAnimations().find(a => a.effect.getKeyframes().length > 2);
      if (!spring) return false;
      spring.pause();
      spring.currentTime = 32;
      const width = panel.getBoundingClientRect().width;
      panel.hidePopover();
      const closing = panel.getBoundingClientRect().width;
      panel.showPopover();
      return Math.abs(width - closing) < 1 && Math.abs(width - panel.getBoundingClientRect().width) < 1;
    });
    assert(reopened, "An interrupted overlay jumped in size");
    await page.keyboard.press("Escape");
    await click("nav [data-page=overview]");
    await page.clock.runFor(80);
    const jump = await page.evaluate(() => {
      const center = () => {
        const r = document.querySelector("nav button svg").getBoundingClientRect();
        return r.left + r.width / 2;
      };
      const before = center();
      document.querySelector(".sa-rail-toggle").click();
      return Math.abs(center() - before);
    });
    assert(jump < 1, "Icon moved on the first collapse frame");
    // Complete the rail resize independently of the JS selection clock.
    await page.locator(".sa-rail-slot").evaluate(slot => new Promise(resolve => {
      const observer = new ResizeObserver(() => {
        observer.disconnect();
        resolve();
      });
      observer.observe(slot);
      for (const animation of slot.getAnimations({ subtree: true })) animation.finish();
    }));
    const gap = () => page.evaluate(() => {
      const fill = document.querySelector("nav .pill path").getBoundingClientRect();
      const row = document.querySelector("nav [aria-current]").getBoundingClientRect();
      return fill.bottom - row.bottom;
    });
    assert(await gap() > 20, "Resizing interrupted vertical selection");
    await page.clock.runFor(480);
    assert(Math.abs(await gap()) < 1, "Highlight missed its row");
    await page.emulateMedia({ reducedMotion: "reduce" });
    await click("nav [data-page=reports]");
    assert(Math.abs(await gap()) < 1, "Reduced motion did not settle immediately");
    // A short dashboard used to leave a white strip below the rail in hosted previews.
    await page.setViewportSize({ width: 1660, height: 1006 });
    const records = new URL("#components/records", url).href;
    await page.goto(records);
    async function checkHeight(frame) {
      await frame.locator(".grid-scroll").waitFor({ state: "attached" });
      await frame.evaluate(() => document.fonts.ready);
      const layout = await frame.evaluate(() => {
        const grid = document.querySelector(".grid-scroll");
        const fills = selector => document.querySelector(selector).getBoundingClientRect().bottom >= innerHeight - 1;
        return { full: fills(".sidebar") && fills("main"), overflow: grid.scrollHeight - grid.clientHeight };
      });
      assert(layout.full, "Workspace ended above the viewport bottom");
      assert(layout.overflow <= 1, "Default page still needs an inner scrollbar on a tall desktop");
    }
    await checkHeight(page);
    for (const mode of ["dark", "glass", "light"]) {
      await click(`#appearance input[value="${mode}"]`);
      assert.equal(await appearance(), mode);
      await page.reload();
      assert.equal(await appearance(), mode, "Reload lost an explicit choice");
      assert(await page.locator(`#appearance input[value="${mode}"]`).isChecked());
    }
    await page.setContent('<style>body{margin:0}iframe{border:0;width:100vw;height:100vh;display:block}</style><iframe></iframe>');
    await page.locator("iframe").evaluate((element, src) => { element.src = src; }, records);
    const embedded = page.frames()[1];
    await checkHeight(embedded);
    await page.setViewportSize({ width: 1660, height: 1250 });
    await checkHeight(embedded);
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
}
