import { expect, type Page, test } from "@playwright/test";
import { installTauriMock, profileName } from "./tauriMock";

// The editor follows ~/.ssh/config while the app runs. The mock below stands for that file.

interface Host {
  alias: string;
  hostName: string | null;
  user: string | null;
  port: number | null;
  identityFile: string | null;
}

interface SshConfigFile {
  hosts: Host[];
  error: string | null;
  // Held reads answer in the order in which the test releases them.
  hold: boolean;
  held: Array<() => void>;
  reads: number;
  read: () => Promise<Host[]>;
}

const POLL_MS = 2500;

function host(alias: string, hostName: string, overrides: Partial<Host> = {}): Host {
  return { alias, hostName, user: null, port: null, identityFile: null, ...overrides };
}

const prod = host("prod", "old.example.com", { user: "deploy", port: 2201 });
const lab = host("lab", "lab.example.com", { user: "tester", port: 2202 });

function installSshConfig(hosts: Host[]) {
  const file: SshConfigFile = {
    hosts,
    error: null,
    hold: false,
    held: [],
    reads: 0,
    read: async () => {
      file.reads += 1;
      // A slow read still delivers what the file contained when the read began.
      const { hosts: content, error } = file;
      if (file.hold) {
        await new Promise<void>((resolve) => file.held.push(resolve));
      }
      if (error) {
        throw error;
      }
      return structuredClone(content);
    },
  };
  window.__SSHNET_SSH_CONFIG__ = file;
}

async function changeFile(page: Page, change: Partial<Pick<SshConfigFile, "hosts" | "error" | "hold">>) {
  await page.evaluate((value) => {
    Object.assign(window.__SSHNET_SSH_CONFIG__!, value);
  }, change);
}

function reads(page: Page) {
  return page.evaluate(() => (window.__SSHNET_SSH_CONFIG__ as SshConfigFile).reads);
}

function heldReads(page: Page) {
  return page.evaluate(() => (window.__SSHNET_SSH_CONFIG__ as SshConfigFile).held.length);
}

// Also lets the app handle the answer. Its timers stand still, but React renders by messages.
async function releaseRead(page: Page, index: number) {
  await page.evaluate(async (item) => {
    (window.__SSHNET_SSH_CONFIG__ as SshConfigFile).held[item]();
    for (let turn = 0; turn < 10; turn += 1) {
      await new Promise<void>((resolve) => {
        const { port1, port2 } = new MessageChannel();
        port1.onmessage = () => resolve();
        port2.postMessage(null);
      });
    }
  }, index);
}

function focusWindow(page: Page) {
  return page.evaluate(() => window.dispatchEvent(new Event("focus")));
}

async function setHidden(page: Page, hidden: boolean) {
  await page.evaluate((value) => {
    Object.defineProperty(document, "hidden", { configurable: true, get: () => value });
    document.dispatchEvent(new Event("visibilitychange"));
  }, hidden);
}

function warnings(page: Page, text: string) {
  return page.evaluate(async (part) => {
    const logs = (await window.__TAURI_INTERNALS__.invoke("get_tunnel_logs")) as Array<{ message: string }>;
    return logs.filter((entry) => entry.message.includes(part)).length;
  }, text);
}

const select = (page: Page) => page.locator(".host-combo select");
const options = (page: Page) => select(page).locator("option");
const sshHost = (page: Page) => page.locator(".host-combo input");
const sshPort = (page: Page) => page.getByLabel("SSH 端口");
const sshUser = (page: Page) => page.getByLabel("SSH 用户");
const editorState = (page: Page) => page.locator(".editor-header span");
const placeholder = "从 .ssh/config 选择";
const empty = "未发现 SSH config";

async function openEditor(page: Page, name = "Office Proxy") {
  await profileName(page, name).click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();
}

async function closeEditor(page: Page) {
  await page.getByRole("button", { name: "关闭编辑面板" }).click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toHaveCount(0);
}

// Opens the editor and chooses `prod`. The read for that choice stays held at the returned index.
async function chooseAndHold(page: Page) {
  await openEditor(page);
  await expect(options(page)).toHaveCount(3);
  await changeFile(page, { hold: true });
  const index = await heldReads(page);
  await select(page).selectOption("prod");
  await expect.poll(() => heldReads(page)).toBe(index + 1);
  return index;
}

async function expectUnchangedOffice(page: Page) {
  await expect(sshHost(page)).toHaveValue("office.example.com");
  await expect(sshPort(page)).toHaveValue("22");
  await expect(sshUser(page)).toHaveValue("appuser");
  await expect(editorState(page)).toHaveText("配置已同步");
}

test.beforeEach(async ({ page }) => {
  await page.clock.install();
  await installTauriMock(page);
  await page.addInitScript(installSshConfig, [prod, lab]);
  await page.goto("/");
  await expect(profileName(page, "Office Proxy")).toBeVisible();
  // From here on, the timers of the app only run when a test moves the clock.
  await page.clock.pauseAt(Date.now() + 60_000);
});

test("follows the file while the editor stays open", async ({ page }) => {
  await openEditor(page);
  await expect(options(page)).toHaveText([placeholder, "prod - old.example.com", "lab - lab.example.com"]);

  await changeFile(page, { hosts: [host("prod", "new.example.com"), host("added", "added.example.com")] });
  await page.clock.runFor(POLL_MS);
  await expect(options(page)).toHaveText([placeholder, "prod - new.example.com", "added - added.example.com"]);
  // Only the list follows the file. The profile changes by a choice alone.
  await expectUnchangedOffice(page);
});

test("reads the file when the editor opens", async ({ page }) => {
  await changeFile(page, { hosts: [host("before-open", "one.example.com")] });
  await openEditor(page);
  await expect(options(page)).toHaveText([placeholder, "before-open - one.example.com"]);

  await closeEditor(page);
  await changeFile(page, { hosts: [host("while-closed", "two.example.com")] });
  await openEditor(page);
  await expect(options(page)).toHaveText([placeholder, "while-closed - two.example.com"]);
});

test("reads the file when the window regains focus or becomes visible", async ({ page }) => {
  await openEditor(page);
  await expect(options(page)).toHaveCount(3);

  await changeFile(page, { hosts: [host("focused", "one.example.com")] });
  await focusWindow(page);
  await expect(options(page)).toHaveText([placeholder, "focused - one.example.com"]);

  await setHidden(page, true);
  const before = await reads(page);
  await changeFile(page, { hosts: [host("visible", "two.example.com")] });
  await page.clock.runFor(4 * POLL_MS);
  expect(await reads(page)).toBe(before);
  await setHidden(page, false);
  await expect(options(page)).toHaveText([placeholder, "visible - two.example.com"]);
});

test("does not read the file while the editor is closed", async ({ page }) => {
  const idle = async () => {
    const before = await reads(page);
    await page.clock.runFor(60_000);
    await focusWindow(page);
    await setHidden(page, false);
    expect(await reads(page)).toBe(before);
  };
  await idle();

  await openEditor(page);
  const opened = await reads(page);
  await page.clock.runFor(4 * POLL_MS);
  expect(await reads(page)).toBe(opened + 4);

  await closeEditor(page);
  await idle();
  // Other pages hide the editor without closing it.
  await openEditor(page);
  await page.getByRole("button", { name: "活动连接", exact: true }).click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toHaveCount(0);
  await idle();
});

test("does not pile up reads on a slow disk", async ({ page }) => {
  await changeFile(page, { hold: true });
  await openEditor(page);
  await expect.poll(() => heldReads(page)).toBe(1);
  const before = await reads(page);
  await page.clock.runFor(10 * POLL_MS);
  expect(await reads(page)).toBe(before);

  await releaseRead(page, 0);
  await page.clock.runFor(POLL_MS);
  expect(await reads(page)).toBe(before + 1);
});

test("enables and disables the list as the file appears, disappears or becomes empty", async ({ page }) => {
  await openEditor(page);
  await expect(select(page)).toBeEnabled();

  await changeFile(page, { hosts: [] });
  await page.clock.runFor(POLL_MS);
  await expect(select(page)).toBeDisabled();
  await expect(options(page)).toHaveText([empty]);

  await changeFile(page, { hosts: [lab] });
  await page.clock.runFor(POLL_MS);
  await expect(select(page)).toBeEnabled();
  await expect(options(page)).toHaveText([placeholder, "lab - lab.example.com"]);
});

test("keeps the last list after a failed read and warns once per distinct error", async ({ page }) => {
  const locked = "读取 SSH config 失败 C:\\Users\\user\\.ssh\\config：os error 32";
  const denied = "读取 SSH config 失败 C:\\Users\\user\\.ssh\\config：os error 5";
  const failWith = async (error: string | null) => {
    await changeFile(page, { error });
    await page.clock.runFor(4 * POLL_MS);
  };
  const counts = async () => [await warnings(page, "os error 32"), await warnings(page, "os error 5")];
  await openEditor(page);
  await expect(options(page)).toHaveCount(3);

  await failWith(locked);
  await expect.poll(counts).toEqual([1, 0]);
  await failWith(denied);
  await expect.poll(counts).toEqual([1, 1]);
  await failWith(locked);
  expect(await counts()).toEqual([1, 1]);
  await expect(select(page)).toBeEnabled();
  await expect(options(page)).toHaveText([placeholder, "prod - old.example.com", "lab - lab.example.com"]);

  await failWith(null);
  await failWith(locked);
  await expect.poll(counts).toEqual([2, 1]);
});

test("does not let an older answer replace a newer one", async ({ page }) => {
  await changeFile(page, { hold: true });
  await openEditor(page);
  await expect.poll(() => heldReads(page)).toBe(1);
  await changeFile(page, { error: "os error 32" });
  await focusWindow(page);
  await changeFile(page, { error: null, hosts: [host("newest", "new.example.com")] });
  await focusWindow(page);
  await expect.poll(() => heldReads(page)).toBe(3);

  await releaseRead(page, 2);
  await expect(options(page)).toHaveText([placeholder, "newest - new.example.com"]);
  await releaseRead(page, 0);
  await releaseRead(page, 1);
  await expect(options(page)).toHaveText([placeholder, "newest - new.example.com"]);
  expect(await warnings(page, "os error 32")).toBe(0);
});

test("leaves the list alone while the file stays the same", async ({ page }) => {
  await openEditor(page);
  await expect(options(page)).toHaveCount(3);
  // Any new rendering moves the marked entry back to the placeholder.
  await select(page).evaluate((element: HTMLSelectElement) => { element.selectedIndex = 2; });
  await changeFile(page, { hold: true });
  await focusWindow(page);
  await releaseRead(page, 0);
  expect(await select(page).evaluate((element: HTMLSelectElement) => element.selectedIndex)).toBe(2);

  await changeFile(page, { hosts: [prod, { ...lab, port: 2299 }] });
  await focusWindow(page);
  await releaseRead(page, 1);
  expect(await select(page).evaluate((element: HTMLSelectElement) => element.selectedIndex)).toBe(0);
});

test("fills in the values that the file has when a host is chosen", async ({ page }) => {
  await openEditor(page);
  await expect(options(page)).toHaveCount(3);
  await changeFile(page, {
    hosts: [host("prod", "new.example.com", { user: "root", port: 2299, identityFile: "C:\\keys\\new" }), lab],
  });
  await select(page).selectOption("prod");

  await expect(sshHost(page)).toHaveValue("new.example.com");
  await expect(sshPort(page)).toHaveValue("2299");
  await expect(sshUser(page)).toHaveValue("root");
  await expect(editorState(page)).toHaveText("有未保存修改");
  await expect(options(page).nth(1)).toHaveText("prod - new.example.com");
  await page.getByRole("button", { name: "高级选项" }).click();
  await expect(page.getByLabel("SSH 密钥路径")).toHaveValue("C:\\keys\\new");
});

test("fills in the listed values when the file cannot be read", async ({ page }) => {
  const stale = "已填入上次读取到的主机信息，可能不是最新内容。";
  await page.getByRole("button", { name: "隐藏", exact: true }).click();
  await openEditor(page);
  await expect(options(page)).toHaveCount(3);
  // A failed poll has already logged this error once.
  await changeFile(page, { error: "os error 32" });
  await focusWindow(page);
  await expect.poll(() => warnings(page, "os error 32")).toBe(1);
  await select(page).selectOption("prod");

  await expect(sshHost(page)).toHaveValue("old.example.com");
  await expect(sshPort(page)).toHaveValue("2201");
  await expect(sshUser(page)).toHaveValue("deploy");
  expect(await warnings(page, "os error 32")).toBe(1);
  await expect.poll(() => warnings(page, stale)).toBe(1);
  await page.locator(".window-tool-item").first().getByRole("button").click();
  await expect(page.locator(".notifications-panel")).toContainText(stale);
});

test("clears the results of the old server when a host is chosen", async ({ page }) => {
  await openEditor(page);
  await page.getByRole("button", { name: "检测当前" }).click();
  const probe = page.locator(".proxy-tools + .inline-status");
  await expect(probe).toHaveClass(/ready/);
  await page.getByRole("button", { name: "扫描指纹" }).click();
  const fingerprint = page.getByText(/SHA256:testFingerprint/);
  await expect(fingerprint).toBeVisible();
  await select(page).selectOption("prod");

  await expect(sshHost(page)).toHaveValue("old.example.com");
  await expect(probe).not.toHaveClass(/ready/);
  await expect(fingerprint).toHaveCount(0);
});

test("says so when the chosen host has just been removed from the file", async ({ page }) => {
  const gone = "所选主机已不在 SSH config 中，当前配置未更改。";
  await page.getByRole("button", { name: "隐藏", exact: true }).click();
  await openEditor(page);
  await expect(options(page)).toHaveCount(3);
  await changeFile(page, { hosts: [lab] });
  await select(page).selectOption("prod");

  await expect(options(page)).toHaveText([placeholder, "lab - lab.example.com"]);
  await expect.poll(() => warnings(page, gone)).toBe(1);
  await expectUnchangedOffice(page);
  // The runtime log is hidden, so the notifications have to tell it.
  await page.locator(".window-tool-item").first().getByRole("button").click();
  await expect(page.locator(".notifications-panel")).toContainText(gone);
});

test("drops a late choice after the profile was switched", async ({ page }) => {
  const choice = await chooseAndHold(page);
  await profileName(page, "Home Lab").click();
  await expect(sshHost(page)).toHaveValue("lab.home.local");
  await releaseRead(page, choice);
  await expect(sshHost(page)).toHaveValue("lab.home.local");
  await expect(editorState(page)).toHaveText("配置已同步");

  // Returning to the first profile does not revive a choice made before.
  await profileName(page, "Office Proxy").click();
  await expect(sshHost(page)).toHaveValue("office.example.com");
  const second = await heldReads(page);
  await select(page).selectOption("prod");
  await expect.poll(() => heldReads(page)).toBe(second + 1);
  await profileName(page, "Home Lab").click();
  await expect(sshHost(page)).toHaveValue("lab.home.local");
  await profileName(page, "Office Proxy").click();
  await expect(sshHost(page)).toHaveValue("office.example.com");
  await releaseRead(page, second);
  await expectUnchangedOffice(page);
});

test("drops a late choice after the editor was closed or hidden", async ({ page }) => {
  const choice = await chooseAndHold(page);
  await closeEditor(page);
  await releaseRead(page, choice);
  await expect(page.getByRole("heading", { name: "编辑配置" })).toHaveCount(0);
  await openEditor(page);
  await expectUnchangedOffice(page);

  // Reopened before the answer arrives.
  const second = await heldReads(page);
  await select(page).selectOption("prod");
  await expect.poll(() => heldReads(page)).toBe(second + 1);
  await closeEditor(page);
  await openEditor(page);
  await releaseRead(page, second);
  await expectUnchangedOffice(page);

  // A search that hides the edited row also hides the editor. It must not pop up again.
  const third = await heldReads(page);
  await select(page).selectOption("prod");
  await expect.poll(() => heldReads(page)).toBe(third + 1);
  await page.getByPlaceholder("搜索配置").fill("Home");
  await expect(page.getByRole("heading", { name: "编辑配置" })).toHaveCount(0);
  await releaseRead(page, third);
  await expect(page.getByRole("heading", { name: "编辑配置" })).toHaveCount(0);
});

test("keeps what was typed while the chosen host was being read", async ({ page }) => {
  const choice = await chooseAndHold(page);
  await sshUser(page).fill("typed-user");
  await page.getByLabel("配置名称").fill("Typed name");
  await releaseRead(page, choice);
  await expect(sshHost(page)).toHaveValue("old.example.com");
  await expect(sshPort(page)).toHaveValue("2201");
  await expect(sshUser(page)).toHaveValue("typed-user");
  await expect(page.getByLabel("配置名称")).toHaveValue("Typed name");

  // With another host typed, the rest of the chosen entry would belong to the wrong server.
  const second = await heldReads(page);
  await select(page).selectOption("lab");
  await expect.poll(() => heldReads(page)).toBe(second + 1);
  await sshHost(page).fill("typed.example.com");
  await releaseRead(page, second);
  await expect(sshHost(page)).toHaveValue("typed.example.com");
  await expect(sshPort(page)).toHaveValue("2201");
  await expect(sshUser(page)).toHaveValue("typed-user");
});

test("applies only the last of two quick choices", async ({ page }) => {
  const first = await chooseAndHold(page);
  await select(page).selectOption("lab");
  await expect.poll(() => heldReads(page)).toBe(first + 2);
  await releaseRead(page, first);
  await expectUnchangedOffice(page);
  await releaseRead(page, first + 1);
  await expect(sshHost(page)).toHaveValue("lab.example.com");
  await expect(sshPort(page)).toHaveValue("2202");
  await expect(sshUser(page)).toHaveValue("tester");
});
