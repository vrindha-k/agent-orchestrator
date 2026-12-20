import { expect, test } from "@playwright/test";
import { randomUUID } from "node:crypto";
import { mkdir } from "node:fs/promises";

test("workflows show their plan and can be resumed from the approval center", async ({
  page,
}) => {
  await page.goto("/");
  await expect(page.getByText("API connected")).toBeVisible();
  await page.getByRole("button", { name: "New workflow" }).click();
  await page.getByRole("button", { name: "Approval checkpoint" }).click();
  const stem =
    "Review the sales data and prepare an evidence-backed report " +
    randomUUID().slice(0, 8);
  await page.getByLabel("Objective").fill(stem);
  await page.getByRole("button", { name: "Start workflow" }).click();
  await expect(
    page.getByRole("heading", { name: "Execution graph" }),
  ).toBeVisible();
  await expect(
    page.getByText("awaiting approval", { exact: true }).first(),
  ).toBeVisible({ timeout: 25000 });
  const id = await page.locator(".run-picker select").inputValue();
  await page.getByRole("button", { name: /^Approvals/ }).click();
  const approval = page
    .locator(".approval-stack article")
    .filter({ hasText: id });
  await expect(approval).toBeVisible({ timeout: 10000 });
  await approval.getByRole("button", { name: "Approve", exact: true }).click();
  await approval.getByRole("button", { name: id, exact: true }).click();
  await expect(page.getByRole("heading", { name: "Final result" })).toBeVisible(
    { timeout: 25000 },
  );
  await expect(
    page.getByRole("heading", { name: "Execution plan" }),
  ).toBeVisible();
  const supervisor = page
    .locator(".react-flow__node")
    .filter({ hasText: "Supervisor" });
  await expect(supervisor).toBeVisible();
  await supervisor.click();
  await expect(
    page.getByRole("heading", { name: "Node inspector" }),
  ).toBeVisible();
  if (process.env.CONDUCTOR_SCREENSHOTS) {
    await mkdir("../docs/screenshots", { recursive: true });
    await page.screenshot({
      path: "../docs/screenshots/live-workflow.png",
      fullPage: true,
    });
  }
  await page.getByRole("button", { name: "Overview", exact: true }).click();
  await expect(page.getByRole("button", { name: stem })).toBeVisible();
  if (process.env.CONDUCTOR_SCREENSHOTS) {
    await page.screenshot({
      path: "../docs/screenshots/overview.png",
      fullPage: true,
    });
  }
});

test("a saved preference is searchable and deletable", async ({ page }) => {
  await page.goto("/");
  await expect(page.getByText("API connected")).toBeVisible();
  await page.getByRole("button", { name: "Memory", exact: true }).click();
  const note = "Use concise quarterly summaries " + randomUUID().slice(0, 8);
  await page.getByLabel("Content").fill(note);
  await page.getByRole("button", { name: "Save memory" }).click();
  await expect(page.getByRole("cell", { name: note })).toBeVisible();
  await page.getByLabel("Semantic query").fill(note);
  await page.getByRole("button", { name: "Search", exact: true }).click();
  await expect(page.getByRole("cell", { name: note })).toBeVisible();
  await page
    .getByRole("row", { name: new RegExp(note) })
    .getByRole("button", { name: "Delete" })
    .click();
  await expect(page.getByRole("cell", { name: note })).toHaveCount(0);
});
