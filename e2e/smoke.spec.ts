import { execFileSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";

import { expect, test } from "@playwright/test";

// The one thing only a browser can see: the production build, served by the real server against the real backend,
// hydrates and renders without an error. Vitest never hydrates and `next build` never runs the page. User journeys
// belong in the backend and Vitest suites, not here.

// Every value the page must show is chosen here, new on each run.
const run = randomBytes(4).toString("hex");
const owner = {
  E2E_USERNAME: `e2e-${run}`,
  E2E_PASSWORD: randomBytes(24).toString("hex"),
  E2E_FIRST_NAME: `Robin-${run}`,
  E2E_ORG_NAME: `Household ${run}`,
};
const account = { name: `Checking ${run}`, opening_balance: "1234.56", currency: "EUR" };
const shownBalance = "€1,234.56";

test.beforeAll(() => {
  execFileSync(
    "docker",
    ["compose", "exec", "-T", ...Object.keys(owner).flatMap((name) => ["-e", name]), "backend", "python", "-"],
    {
      cwd: path.join(__dirname, ".."),
      env: { ...process.env, ...owner },
      input: readFileSync(path.join(__dirname, "bootstrap.py")),
      stdio: ["pipe", "inherit", "inherit"],
    },
  );
});

test("the production build hydrates the signed-in shell and the accounts page without an error", async ({ page }) => {
  // page.request shares the page's cookies, so this login leaves the browser with the refresh cookie. The page then
  // loads from the server and hydrates, which a client-side navigation from the login form would skip.
  const login = await page.request.post("/api/v1/auth/login", {
    data: { login: owner.E2E_USERNAME, password: owner.E2E_PASSWORD },
  });
  await expect(login).toBeOK();
  const headers = { Authorization: `Bearer ${(await login.json()).access_token}` };
  const types = await page.request.get("/api/v1/account-types", { headers });
  await expect(types).toBeOK();
  const checking = (await types.json()).find((type: { slug: string }) => type.slug === "checking");
  const created = await page.request.post("/api/v1/accounts", {
    headers,
    data: { ...account, account_type_id: checking.id },
  });
  await expect(created).toBeOK();

  // React reports a hydration mismatch in production as an uncaught error (minified, #418 and its neighbours).
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(`uncaught: ${error.message}`));
  page.on("console", (message) => {
    if (message.type() === "error") errors.push(`console: ${message.text()} (${message.location().url})`);
  });
  // The only third party the page loads. An outage there is not our error.
  await page.route("https://fonts.googleapis.com/**", (route) => route.fulfill({ contentType: "text/css", body: "" }));

  await page.goto("/accounts");

  // Soft, so one run reports every broken part and always reaches the error list.
  const sidebar = page.getByRole("complementary");
  await expect.soft(sidebar).toContainText(owner.E2E_FIRST_NAME);
  await expect.soft(sidebar).toContainText(owner.E2E_ORG_NAME);
  const main = page.getByRole("main");
  await expect.soft(main).toContainText(account.name);
  // Exact: the row also says "Opening: €1,234.56", which must not stand in for the balance.
  await expect.soft(main.getByText(shownBalance, { exact: true })).toBeVisible();

  await page.waitForLoadState("networkidle");
  expect(errors).toEqual([]);
});
