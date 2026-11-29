import { expect, test } from "@playwright/test";
import { installMocks, openRequests } from "./fixtures";

test("operator signs in, sees a rejected key, then reaches the dashboard", async ({ page }) => {
  const state = await installMocks(page, { signedIn: false });
  await page.goto("./");

  await expect(page.getByRole("heading", { name: "Connect to the console" })).toBeVisible();
  await page.getByLabel("Admin API key").fill("wrong-key");
  await page.getByRole("button", { name: "Open control plane" }).click();
  await expect(page.getByText("That admin key was rejected by the gateway.")).toBeVisible();

  await page.getByLabel("Admin API key").fill("e2e-admin");
  await page.getByRole("button", { name: "Open control plane" }).click();
  await expect(page.getByRole("heading", { name: "Routing that recovers itself." })).toBeVisible();
  await expect(page.getByText("mock-primary").first()).toBeVisible();
  expect(state.healthStatus).toBe(200);
});

test("requests ledger filters by status, provider, tenant, feature and class, then drills down", async ({
  page,
}) => {
  const state = await installMocks(page);
  await page.goto("requests");
  await expect(page.getByRole("heading", { name: "Every attempt, accounted for." })).toBeVisible();
  await expect(page.getByRole("link", { name: /req_alph/ })).toBeVisible();
  await expect(page.getByRole("link", { name: /req_beta/ })).toBeVisible();

  await page.getByLabel("Status").selectOption("success");
  await expect(page.getByRole("link", { name: /req_beta/ })).toHaveCount(0);
  await page.getByLabel("Provider").selectOption("mock-primary");
  await page.getByLabel("Tenant ID").fill("tenant-acme");
  await page.getByLabel("Feature").fill("checkout");
  await page.getByLabel("Class").fill("interactive");

  await expect
    .poll(() => state.queries.at(-1) ?? "")
    .toContain("tenant_id=tenant-acme");
  await expect
    .poll(() => state.queries.at(-1) ?? "")
    .toContain("feature=checkout");
  await expect
    .poll(() => state.queries.at(-1) ?? "")
    .toContain("request_class=interactive");
  await expect
    .poll(() => state.queries.at(-1) ?? "")
    .toContain("provider=mock-primary");

  await page.getByRole("link", { name: /req_alph/ }).click();
  await expect(page).toHaveURL(/\/requests\/req_alpha_0001$/);
  await expect(page.getByRole("heading", { name: "Served successfully." })).toBeVisible();
  await expect(page.getByText("mock-primary/fast")).toBeVisible();
  await expect(page.getByText("Served successfully.")).toBeVisible();
});

test("tenant filter isolates rows and the empty state is explicit", async ({ page }) => {
  const state = await installMocks(page);
  await page.goto("requests");
  await expect(page.getByRole("link", { name: /req_alph/ })).toBeVisible();

  await page.getByLabel("Tenant ID").fill("tenant-beta");
  await expect(page.getByRole("link", { name: /req_beta/ })).toBeVisible();
  await expect(page.getByRole("link", { name: /req_alph/ })).toHaveCount(0);
  await expect.poll(() => state.queries.at(-1) ?? "").toContain("tenant_id=tenant-beta");

  state.requestsEmpty = true;
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(page.getByText("No matching requests")).toBeVisible();
  await expect(page.getByText("Adjust the filters or send traffic through the gateway.")).toBeVisible();
});

test("loading skeletons and a retryable error state are visible", async ({ page }) => {
  const state = await installMocks(page);
  state.requestsDelayMs = 1_200;
  await page.goto("requests");
  await expect(page.locator(".skeleton").first()).toBeVisible();
  await expect(page.getByRole("link", { name: /req_alph/ })).toBeVisible();

  state.requestsError = 503;
  await page.reload();
  await expect(page.getByRole("heading", { name: "Could not load this view" })).toBeVisible();
  await expect(page.getByText("ledger unavailable")).toBeVisible();

  state.requestsError = null;
  await page.getByRole("button", { name: "Retry" }).click();
  await expect(page.getByRole("link", { name: /req_alph/ })).toBeVisible();
});

test("costs filters, window and tenant drill-down reach the request ledger", async ({ page }) => {
  const state = await installMocks(page);
  await page.goto("costs");
  await expect(page.getByRole("heading", { name: "Know what every token costs." })).toBeVisible();
  await expect(page.getByText("Estimated cost", { exact: true })).toBeVisible();
  await expect(page.getByText("$0.0165").first()).toBeVisible();

  await page.getByLabel("Cost window").selectOption("60");
  await page.locator("#cost-tenant").selectOption("tenant-acme");
  await page.locator("#cost-feature").fill("checkout");
  await page.getByRole("button", { name: "Apply" }).click();
  await expect.poll(() => state.costQueries.at(-1) ?? "").toContain("window_minutes=60");
  await expect.poll(() => state.costQueries.at(-1) ?? "").toContain("tenant_id=tenant-acme");
  await expect(page.getByRole("row", { name: /Acme/ })).toBeVisible();
  await expect(page.getByRole("row", { name: /Beta/ })).toHaveCount(0);

  await page.getByRole("link", { name: "Inspect requests" }).click();
  await expect(page).toHaveURL(/tenant_id=tenant-acme/);
  await expect(page).toHaveURL(/feature=checkout/);
  await expect(page.getByRole("link", { name: /req_alph/ })).toBeVisible();
  await expect(page.getByRole("link", { name: /req_beta/ })).toHaveCount(0);
  expect(state.queries.length).toBeGreaterThan(0);
});

test("primary navigation is interactive and an unauthorized session fails closed", async ({ page }) => {
  const state = await installMocks(page);
  await page.goto("requests");
  await page.getByRole("navigation", { name: "Primary" }).getByRole("link", { name: "Costs" }).click();
  await expect(page.getByRole("heading", { name: "Know what every token costs." })).toBeVisible();

  state.unauthorized = true;
  await page.getByRole("navigation", { name: "Primary" }).getByRole("link", { name: "Requests" }).click();
  await expect(page.getByRole("heading", { name: "Could not load this view" })).toBeVisible();
  await expect(page.getByText("unauthorized")).toBeVisible();
  await expect(page.getByRole("link", { name: /req_alph/ })).toHaveCount(0);
});
