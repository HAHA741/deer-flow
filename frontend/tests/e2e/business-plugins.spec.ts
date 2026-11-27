import { createHash } from "node:crypto";
import { mkdir, readFile } from "node:fs/promises";
import path from "node:path";

import { expect, test } from "@playwright/test";

import { mockLangGraphAPI } from "./utils/mock-api";

test("Doudian opens a conversation and displays the linked weekly report", async ({
  page,
  context,
  baseURL,
}) => {
  mockLangGraphAPI(page);
  await context.addCookies([{ name: "locale", value: "zh-CN", url: baseURL! }]);
  const assets = "../extensions/doudian/deerflow_extension_doudian/static";
  const source = await readFile(path.join(assets, "index.mjs"), "utf8");
  const css = await readFile(path.join(assets, "styles.css"), "utf8");
  const revision = createHash("sha256").update(source).digest("hex");
  const assetBase = `/api/plugins/doudian/assets/${revision}/static`;
  const entry = `${assetBase}/index.mjs`;
  await page.route("**/api/plugins", (route) =>
    route.fulfill({
      json: [
        {
          namespace: "doudian",
          title: "抖店助手",
          description: "",
          module: "doudian.v1",
          entry,
          transport: "assets-v1",
          backend_actions: [
            "get_connection",
            "begin_connection",
            "check_connection",
            "get_weekly_report_snapshot",
          ],
          settings: { enabled: true },
        },
      ],
    }),
  );
  await page.route(`**${entry}`, (route) =>
    route.fulfill({ body: source, contentType: "text/javascript" }),
  );
  await page.route(`**${assetBase}/styles.css`, (route) =>
    route.fulfill({ body: css, contentType: "text/css" }),
  );
  const actions: string[] = [];
  const reportId = "50d46da11b504da7a4060a696c002b42";
  await page.route("**/api/plugins/doudian/actions/*", (route) => {
    const action = new URL(route.request().url()).pathname.split("/").at(-1)!;
    actions.push(action);
    if (action === "get_weekly_report_snapshot") {
      expect(route.request().postDataJSON()).toEqual({ report_id: reportId });
      return route.fulfill({
        json: {
          status: "ready",
          title: "商品销量周报",
          period: { start_date: "2026-11-20", end_date: "2026-11-26" },
          scope: { type: "all", products: [] },
          markdown: "# 商品销量周报\n共支付 631 件。",
          sections: [
            { title: "统计口径", paragraphs: ["全店支付件数：631 件"] },
            { title: "每日支付件数", columns: ["支付日", "件数"], rows: [["2026-11-26", 90]] },
          ],
        },
      });
    }
    if (action === "begin_connection")
      return route.fulfill({ json: { source: "mock" } });
    const connected = action === "check_connection";
    return route.fulfill({
      json: {
        status: connected ? "connected" : "disconnected",
        source: "mock",
        shop_name: connected ? "鳕鱼片模拟店铺" : null,
      },
    });
  });

  await page.goto("/workspace/extensions/doudian/assistant/chats/new");
  await expect
    .poll(() => actions.slice(-3))
    .toEqual(["get_connection", "begin_connection", "check_connection"]);
  await expect(
    page.getByRole("heading", { name: "抖店助手", exact: true }),
  ).toHaveCount(1);
  const surface = page.getByRole("region", { name: "抖店助手", exact: true });
  await expect(surface.getByRole("button")).toHaveCount(0);
  await expect(surface.getByRole("link")).toHaveCount(1);
  await expect(surface.getByRole("link", { name: "数据明细" })).toHaveAttribute(
    "href",
    "/workspace/extensions/doudian/overview",
  );
  await page.goto(`/workspace/extensions/doudian/overview?weekly=2026-11-26&report_id=${reportId}`);
  await expect(page.getByRole("heading", { name: "商品销量周报" })).toBeVisible();
  await expect(page.getByText("全店支付件数：631 件")).toBeVisible();
  await expect(page.getByRole("cell", { name: "90", exact: true })).toBeVisible();
  expect(actions.slice(3)).toEqual(["get_weekly_report_snapshot"]);
});

for (const plugin of [
  {
    id: "dingtalk",
    name: "DingTalk group notifications",
    fields: { access_token: "fixture-token", sign_secret: "fixture-secret" },
  },
  {
    id: "wecom",
    name: "WeCom group notifications",
    fields: { webhook_key: "fixture-key" },
  },
  {
    id: "hubspot",
    name: "HubSpot CRM",
    fields: { access_token: "fixture-token" },
  },
]) {
  test(`${plugin.id} configures bundled tools without a server URL`, async ({
    page,
  }) => {
    mockLangGraphAPI(page);
    const errors: string[] = [];
    page.on("pageerror", (error) => errors.push(error.message));
    let submission: Record<string, unknown> | undefined;
    let configured = false;
    const connectionName = `team-${plugin.id}`;
    await page.route("**/api/mcp/personal/config", (route) =>
      route.fulfill({
        json: {
          mcp_servers: configured
            ? {
                [connectionName]: {
                  enabled: true,
                  type: "stdio",
                  command: "python",
                  env: { TOKEN: "***" },
                  capability: {
                    id: `fixture-${plugin.id}`,
                    plugin_id: plugin.id,
                    version: "2",
                  },
                },
              }
            : {},
        },
      }),
    );
    await page.route("**/api/capabilities/installations", (route) => {
      submission = route.request().postDataJSON() as Record<string, unknown>;
      configured = true;
      return route.fulfill({ json: { items: [], can_manage: true } });
    });
    await page.goto(`/workspace/capabilities?plugin=${plugin.id}`);
    const dialog = page.getByRole("dialog");
    await expect(
      dialog.getByRole("heading", { name: plugin.name }),
    ).toBeVisible();
    await expect(dialog.getByLabel("Server URL")).toHaveCount(0);
    await dialog.getByLabel("Connection name").fill(connectionName);
    for (const [key, value] of Object.entries(plugin.fields)) {
      const field = dialog.locator(`#plugin-field-${key}`);
      await expect(field).toHaveAttribute("type", "password");
      await field.fill(value);
    }
    const screenshotDirectory = process.env.CAPABILITY_SCREENSHOT_DIR;
    if (plugin.id === "hubspot" && screenshotDirectory) {
      await mkdir(screenshotDirectory, { recursive: true });
      await page.screenshot({
        path: path.join(screenshotDirectory, "hubspot-configuration-en.png"),
      });
    }
    await dialog.getByRole("button", { name: "Save configuration" }).click();
    await expect(dialog).toHaveCount(0);
    expect(submission).toEqual({
      plugin_id: plugin.id,
      name: connectionName,
      configuration: plugin.fields,
      scope: "user",
    });
    await expect(
      page.locator("article").filter({ hasText: connectionName }),
    ).toHaveCount(1);
    expect(errors).toEqual([]);
  });
}

test("rejected credentials remain editable and are not marked configured", async ({
  page,
}) => {
  mockLangGraphAPI(page);
  await page.route("**/api/capabilities/installations", (route) =>
    route.fulfill({
      status: 422,
      json: { detail: "Invalid credential: access_token" },
    }),
  );
  await page.goto("/workspace/capabilities?plugin=hubspot");
  const dialog = page.getByRole("dialog");
  await dialog.locator("#plugin-field-access_token").fill("invalid value");
  await dialog.getByRole("button", { name: "Save configuration" }).click();
  await expect(dialog.getByRole("alert")).toBeVisible();
  await expect(
    dialog.getByRole("button", { name: "Save configuration" }),
  ).toBeEnabled();
  await expect(dialog.locator("#plugin-field-access_token")).toHaveValue(
    "invalid value",
  );
});

test("ordinary users see shared connections read-only and configure their own credentials", async ({
  page,
}) => {
  mockLangGraphAPI(page);
  await page.route("**/api/v1/auth/me", (route) =>
    route.fulfill({
      json: {
        id: "member",
        email: "member@example.test",
        system_role: "user",
        needs_setup: false,
      },
    }),
  );
  const connection = {
    id: "shared-hubspot",
    plugin_id: "hubspot",
    adapter: "mcp",
    name: "Team CRM",
    reference: "team-crm",
    installed: true,
    enabled: true,
    auth_status: "configured",
    health: "unknown",
    scope: "deployment",
  };
  // Both adapters project the same MCP installation, not a second account.
  for (const adapter of ["mcp", "business"]) {
    await page.route(
      `**/api/capabilities/installations/${adapter}?scope=all`,
      (route) =>
        route.fulfill({ json: { items: [connection], can_manage: false } }),
    );
  }
  await page.goto("/workspace/capabilities");
  // The local preview starts with an SSR admin. Use the real account-refresh
  // event to apply the mocked ordinary-user session after hydration.
  await expect(
    page.getByRole("textbox", { name: "Search plugins by name or purpose" }),
  ).toBeEnabled();
  await page.evaluate(() =>
    document.dispatchEvent(new Event("visibilitychange")),
  );
  const platform = page.getByRole("region", {
    name: "Platform provided",
    exact: true,
  });
  const personal = page.getByRole("region", {
    name: "My plugins",
    exact: true,
  });
  await expect(
    platform.getByRole("button", {
      name: "Setup guide Firecrawl",
      exact: true,
    }),
  ).toBeVisible();
  await expect(
    platform.locator("article").filter({ hasText: "Team CRM" }),
  ).toHaveCount(1);
  await expect(
    personal.locator("article").filter({ hasText: "Team CRM" }),
  ).toHaveCount(0);
  await expect(
    personal.getByRole("button", { name: "Add MCP plugin (My plugins)" }),
  ).toBeVisible();
  await expect(
    personal.locator("article").filter({ hasText: "HubSpot" }),
  ).toContainText("Not configured");
  await expect(
    page.locator("article").filter({ hasText: "Team CRM" }),
  ).toHaveCount(1);
  await expect(
    page.locator("article").filter({ hasText: "Team CRM" }).getByRole("switch"),
  ).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "Add MCP plugin (My plugins)" }),
  ).toHaveCount(1);
  await page
    .getByRole("button", {
      name: "Configure WeCom group notifications",
      exact: true,
    })
    .click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.locator("#plugin-field-webhook_key")).toBeEnabled();
  await expect(dialog.locator("#plugin-field-webhook_key")).toHaveValue("");
  await expect(
    dialog.getByRole("button", { name: "Save configuration" }),
  ).toBeEnabled();
});
