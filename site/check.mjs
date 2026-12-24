// node site/check.mjs _site (see harness.mjs)
import { check } from "./harness.mjs";

await check(process.argv[2] || "_site", async (page, name, assert) => {
  await page.waitForSelector("#src .ran");
  assert.equal(await page.locator("#src .part").count(), 1);
  const before = await page.locator("#src .missed").count();
  assert.ok(before > 0);
  await page.getByLabel("silver customers").check();
  assert.ok(await page.locator("#src .missed").count() < before);
  for (const box of await page.locator("#tests input").all()) await box.check();
  assert.equal(await page.locator("#lines").textContent(), "100%");
  assert.equal(await page.locator("#branches").textContent(), "100%");
  await page.getByRole("tab", { name: "lcov" }).click();
  assert.match(await page.locator("#report").textContent(), /^DA:/m);
  for (const box of (await page.locator("#tests input").all()).slice(3)) await box.uncheck();
  await page.getByRole("tab", { name: "text" }).click();
});
