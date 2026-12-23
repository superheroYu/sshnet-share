import { readFileSync } from "node:fs";
import { expect, Page, test } from "@playwright/test";

type ProxyProtocol = "http" | "socks5";
type AuthMethod = "key" | "agent" | "password";

interface Profile {
  id: string;
  schemaVersion: number;
  name: string;
  localProxyHost: "127.0.0.1";
  localProxyPort: number;
  localProxyProtocol: ProxyProtocol;
  allowUnverifiedProxy?: boolean;
  unverifiedProxyScope?: Pick<Profile, "id" | "localProxyHost" | "localProxyPort" | "localProxyProtocol"
    | "sshHost" | "sshPort" | "sshUser" | "remoteBindHost" | "remoteProxyPort"> | null;
  tunnelMode?: "standard" | "autoRelease";
  sshHost: string;
  sshPort: number;
  sshUser: string;
  authMethod: AuthMethod;
  privateKeyPath: string;
  connectTimeoutSeconds: number;
  helperStartupTimeoutSeconds?: number;
  limitInFlight?: boolean;
  flowControl?: "stable" | "throughput" | "weakNetwork";
  reconnectEnabled: boolean;
  reconnectIntervalSeconds: number;
  rememberSshPassword: boolean;
  remoteBindHost: "127.0.0.1";
  remoteProxyPort: number;
  noProxy: string[];
}

declare global {
  interface Window {
    __TAURI_INTERNALS__: {
      invoke: (cmd: string, args?: Record<string, any>) => Promise<unknown>;
      transformCallback: (callback?: (event: any) => void) => number;
      unregisterCallback: (id: number) => undefined;
      convertFileSrc: (filePath: string) => string;
      metadata: {
        currentWindow: { label: string };
        currentWebview: { label: string };
      };
    };
    __SSHNET_TEST_CONTROLS__?: {
      loadProfilesError?: string;
      holdLoad?: boolean;
      releaseLoad?: () => void;
      holdStart?: boolean;
      holdStop?: boolean;
      holdPoll?: boolean;
      releasePoll?: () => void;
      holdProbe?: boolean;
      releaseProbe?: () => void;
      probeResult?: { reachable: boolean; protocol: ProxyProtocol | null; detail: string };
      startInBackground?: boolean;
      remotePortRetry?: string;
      releaseStart?: () => void;
      releaseStop?: () => void;
      hostKeyTrustAction?: "new" | "unchanged" | "replace";
      trustHostKeyRequests?: Array<{ allowReplace?: boolean }>;
      lastExportFilter?: {
        levels: string[];
        profileId: string | null;
        source: string | null;
        fromTimestampMs?: number | null;
        toTimestampMs?: number | null;
      };
      lastPreviewFilter?: {
        levels: string[];
        profileId: string | null;
        source: string | null;
        fromTimestampMs?: number | null;
        toTimestampMs?: number | null;
      };
      clearLogCount?: number;
      diagnosticBundleExportCount?: number;
      updateAvailable?: boolean;
      updateCheckCount?: number;
      updateInstallCount?: number;
      updateInstallError?: string;
      failedInstallRestartCount?: number;
      failedInstallRestartError?: string;
      restartCount?: number;
      dialogOpenResult?: string | string[] | null;
      saveProfilesError?: string;
      holdSave?: boolean;
      releaseSave?: () => void;
      discoveryDetail?: string;
      discoveryError?: string;
      lastSavedProfiles?: Profile[];
      saveProfilesCount?: number;
      lastStartedProfile?: Profile;
      copiedCommand?: string;
      lastStartupPreferences?: { silentStartOnBoot: boolean };
      lastRevealedPath?: string;
      emitTauriEvent?: (event: string, payload: unknown) => void;
      setTunnelStatus?: (profileId: string, status: unknown) => void;
    };
  }
}

function profile(overrides: Partial<Profile>): Profile {
  return {
    id: "profile-office",
    schemaVersion: 2,
    name: "Office Proxy",
    localProxyHost: "127.0.0.1",
    localProxyPort: 2334,
    localProxyProtocol: "http",
    sshHost: "office.example.com",
    sshPort: 22,
    sshUser: "appuser",
    authMethod: "key",
    privateKeyPath: "C:\\Users\\user\\.ssh\\id_ed25519",
    connectTimeoutSeconds: 10,
    reconnectEnabled: false,
    reconnectIntervalSeconds: 10,
    rememberSshPassword: false,
    remoteBindHost: "127.0.0.1",
    remoteProxyPort: 27890,
    noProxy: ["localhost", "127.0.0.1", "::1"],
    ...overrides,
  };
}

const packageVersion: string = JSON.parse(readFileSync("package.json", "utf8")).version;

// Exercise an upgrade from the candidate to the matching stable version.
const [major, minor, patch] = packageVersion.split("-")[0].split(".");
const updateVersion = packageVersion.includes("-")
  ? [major, minor, patch].join(".")
  : [major, minor, Number(patch) + 1].join(".");

async function installTauriMock(page: Page) {
  await page.addInitScript(({ initialProfiles, packageVersion, updateVersion }) => {
    window.localStorage.clear();
    window.confirm = () => true;

    const clone = <T>(value: T): T => JSON.parse(JSON.stringify(value)) as T;
    // Presets let a test control commands that run while the page loads.
    window.__SSHNET_TEST_CONTROLS__ = JSON.parse(
      window.sessionStorage.getItem("mockControls") ?? "{}",
    );
    let callbackId = 0;
    const callbacks = new Map<number, (event: any) => void>();
    const eventListeners = new Map<string, Set<number>>();
    const emitTauriEvent = (event: string, payload: unknown) => {
      for (const id of eventListeners.get(event) ?? []) {
        callbacks.get(id)?.({ event, payload, id });
      }
    };
    window.__SSHNET_TEST_CONTROLS__!.emitTauriEvent = emitTauriEvent;
    const waitForTestHold = (
      holdKey: "holdLoad" | "holdSave" | "holdStart" | "holdStop" | "holdPoll" | "holdProbe",
      releaseKey: "releaseLoad" | "releaseSave" | "releaseStart" | "releaseStop" | "releasePoll" | "releaseProbe",
    ) =>
      new Promise<void>((resolve) => {
        const controls = window.__SSHNET_TEST_CONTROLS__;
        if (!controls?.[holdKey]) {
          resolve();
          return;
        }
        controls[releaseKey] = () => {
          controls[holdKey] = false;
          controls[releaseKey] = undefined;
          resolve();
        };
      });
    const storedProfiles = window.sessionStorage.getItem("mockProfiles");
    if (storedProfiles) {
      initialProfiles = JSON.parse(storedProfiles);
    }
    const state = {
      profiles: clone(initialProfiles),
      savedPasswords: new Map<string, string>(),
      startOnBoot: false,
      startupPreferences: { silentStartOnBoot: true },
      statuses: Object.fromEntries(
        initialProfiles.map((item) => [
          item.id,
          { status: "stopped", detail: "隧道未启动。", pid: null },
        ]),
      ),
      logs: [
        {
          id: 1,
          timestampMs: Date.now(),
          level: "INFO",
          source: "app",
          profileId: null,
          message: "SSHNet Share started",
        },
        {
          id: 2,
          timestampMs: Date.now(),
          level: "WARN",
          source: "ssh_stderr",
          profileId: "profile-home",
          message: "Home warning",
        },
        {
          id: 3,
          timestampMs: Date.now(),
          level: "ERROR",
          source: "ssh_stderr",
          profileId: "profile-office",
          message: "Office error",
        },
      ],
      appEvents: [] as Array<{
        id: number;
        timestampMs: number;
        level: "INFO" | "WARN" | "ERROR";
        category: string;
        title: string;
        message: string;
        profileId?: string | null;
      }>,
    };

    // Like the backend, a saved password only counts for the server it was entered for.
    const passwordTarget = (target: Profile) => `${target.sshUser}@${target.sshHost}:${target.sshPort}`;

    window.__SSHNET_TEST_CONTROLS__!.setTunnelStatus = (profileId, status) => {
      state.statuses[profileId] = clone(status);
    };

    window.__TAURI_INTERNALS__ = {
      invoke: async (cmd: string, args: Record<string, any> = {}) => {
        switch (cmd) {
          case "get_environment_status":
            return [
              {
                key: "ssh",
                label: "OpenSSH Client",
                status: "ready",
                detail: "OpenSSH_for_Windows_9.5p2",
              },
              {
                key: "ssh-keyscan",
                label: "ssh-keyscan",
                status: "ready",
                detail: "available",
              },
              {
                key: "webview2",
                label: "WebView2 Runtime",
                status: "ready",
                detail: "ready",
              },
              {
                key: "profile-store",
                label: "Profile Store",
                status: "ready",
                detail: "ready",
              },
            ];
          case "load_profiles": {
            await waitForTestHold("holdLoad", "releaseLoad");
            const loadError = window.__SSHNET_TEST_CONTROLS__?.loadProfilesError;
            if (loadError) {
              // Tauri rejects with the error string returned by the command.
              throw loadError;
            }
            return clone(state.profiles);
          }
          case "save_profiles":
            window.__SSHNET_TEST_CONTROLS__!.saveProfilesCount =
              (window.__SSHNET_TEST_CONTROLS__!.saveProfilesCount ?? 0) + 1;
            await waitForTestHold("holdSave", "releaseSave");
            // Checked last, so that a held save can still fail.
            if (window.__SSHNET_TEST_CONTROLS__!.saveProfilesError) {
              throw window.__SSHNET_TEST_CONTROLS__!.saveProfilesError;
            }
            state.profiles = clone(args.profiles);
            window.__SSHNET_TEST_CONTROLS__!.lastSavedProfiles = clone(state.profiles);
            return clone(state.profiles);
          case "plugin:dialog|open":
            return window.__SSHNET_TEST_CONTROLS__?.dialogOpenResult ?? null;
          case "list_ssh_config_hosts":
            return [
              {
                alias: "office-via-config",
                hostName: "ssh.config.example.com",
                user: "deploy",
                port: 2222,
                identityFile: "C:\\Users\\user\\.ssh\\config_key",
              },
            ];
          case "get_tunnel_status": {
            const snapshot = state.statuses[String(args.profileId)] ?? {
              status: "stopped",
              detail: "隧道未启动。",
              pid: null,
            };
            if (args.profileId === "profile-office") {
              await waitForTestHold("holdPoll", "releasePoll");
            }
            return snapshot;
          }
          case "get_tunnel_logs":
            return clone(state.logs);
          case "get_app_events":
            return clone(state.appEvents);
          case "record_app_event": {
            const event = {
              id: state.appEvents.length + 1,
              timestampMs: Date.now(),
              level: args.level ?? "INFO",
              category: args.category ?? "updates",
              title: String(args.title ?? ""),
              message: String(args.message ?? ""),
              profileId: args.profileId ?? null,
            };
            state.appEvents.push(event);
            emitTauriEvent("sshnet-event", event);
            return clone(event);
          }
          case "append_app_log":
            const entry = {
              id: state.logs.length + 1,
              timestampMs: Date.now(),
              level: args.level ?? "INFO",
              source: "app",
              profileId: null,
              message: String(args.message ?? ""),
            };
            state.logs.push(entry);
            emitTauriEvent("sshnet-log-entry", entry);
            return null;
          case "clear_tunnel_logs":
            state.logs = [];
            window.__SSHNET_TEST_CONTROLS__!.clearLogCount =
              (window.__SSHNET_TEST_CONTROLS__!.clearLogCount ?? 0) + 1;
            return null;
          case "has_saved_ssh_password":
            return state.savedPasswords.get(args.profile.id) === passwordTarget(args.profile);
          case "forget_saved_ssh_password":
            state.savedPasswords.delete(String(args.profileId));
            return null;
          case "get_known_hosts_status":
            return {
              status: "missing",
              detail: "尚未信任该服务器 Host Key。",
              marker: String(args.profile?.sshHost ?? "office.example.com"),
              path: "C:\\Users\\user\\AppData\\Roaming\\sshnet\\known_hosts",
              trustedKeys: [],
              trustedKeySetId: "empty",
            };
          case "probe_local_proxy":
            await waitForTestHold("holdProbe", "releaseProbe");
            return window.__SSHNET_TEST_CONTROLS__?.probeResult ?? {
              reachable: true,
              protocol: args.profile?.localProxyProtocol ?? "http",
              detail: "本地代理可用。",
            };
          case "discover_local_proxies":
            if (window.__SSHNET_TEST_CONTROLS__?.discoveryError) {
              throw window.__SSHNET_TEST_CONTROLS__.discoveryError;
            }
            if (window.__SSHNET_TEST_CONTROLS__?.discoveryDetail) {
              return {
                candidates: [],
                scannedPorts: [2334, 7890],
                detail: window.__SSHNET_TEST_CONTROLS__.discoveryDetail,
              };
            }
            return {
              candidates: [
                {
                  host: "127.0.0.1",
                  port: 2334,
                  protocol: "http",
                  source: "profile",
                  detail: "profile port",
                },
              ],
              scannedPorts: [2334, 7890],
              detail: "已发现 1 个本地代理。",
            };
          case "scan_host_keys":
            return {
              profileId: args.profile?.id ?? "profile-office",
              marker: args.profile?.sshHost ?? "office.example.com",
              host: args.profile?.sshHost ?? "office.example.com",
              port: args.profile?.sshPort ?? 22,
              hostKeys: ["office.example.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIE2E"],
              fingerprints: [
                {
                  host: args.profile?.sshHost ?? "office.example.com",
                  algorithm: "ssh-ed25519",
                  fingerprint: "SHA256:testFingerprint",
                  keyId: "test-key",
                },
              ],
              existingKeys:
                window.__SSHNET_TEST_CONTROLS__?.hostKeyTrustAction === "replace"
                  ? [
                      {
                        host: args.profile?.sshHost ?? "office.example.com",
                        algorithm: "ssh-ed25519",
                        fingerprint: "SHA256:oldFingerprint",
                        keyId: "old-key",
                      },
                    ]
                  : [],
              existingKeySetId:
                window.__SSHNET_TEST_CONTROLS__?.hostKeyTrustAction === "replace"
                  ? "old-key-set"
                  : "empty",
              scannedKeySetId: "scan-1",
              trustAction: window.__SSHNET_TEST_CONTROLS__?.hostKeyTrustAction ?? "new",
              scannedAt: Date.now(),
              detail: "扫描到 1 条 host key。",
            };
          case "trust_host_keys":
            window.__SSHNET_TEST_CONTROLS__!.trustHostKeyRequests = [
              ...(window.__SSHNET_TEST_CONTROLS__!.trustHostKeyRequests ?? []),
              { allowReplace: args.request?.allowReplace },
            ];
            return {
              status: "trusted",
              detail: "已信任 1 条当前服务器 Host Key。",
              marker: args.profile?.sshHost ?? "office.example.com",
              path: "C:\\Users\\user\\AppData\\Roaming\\sshnet\\known_hosts",
              trustedKeys: [
                {
                  host: args.profile?.sshHost ?? "office.example.com",
                  algorithm: "ssh-ed25519",
                  fingerprint: "SHA256:testFingerprint",
                  keyId: "test-key",
                },
              ],
              trustedKeySetId: "scan-1",
            };
          case "start_tunnel": {
            const target = args.profile;
            window.__SSHNET_TEST_CONTROLS__!.lastStartedProfile = clone(target);
            if (target.authMethod === "password" && !args.authSecret) {
              if (!target.rememberSshPassword || state.savedPasswords.get(target.id) !== passwordTarget(target)) {
                throw new Error("password auth requires an authSecret");
              }
            }
            const launching = {
              status: target.authMethod === "password" ? "authenticating" : "connecting",
              detail: "starting",
              pid: null,
            };
            state.statuses[target.id] = launching;
            await waitForTestHold("holdStart", "releaseStart");
            if (window.__SSHNET_TEST_CONTROLS__?.startInBackground || state.statuses[target.id] !== launching) {
              return launching;
            }
            const retry = window.__SSHNET_TEST_CONTROLS__?.remotePortRetry;
            if (retry) {
              state.statuses[target.id] = { status: "reconnecting", detail: retry, pid: null };
              return state.statuses[target.id];
            }
            if (target.authMethod === "password" && target.rememberSshPassword && args.authSecret) {
              state.savedPasswords.set(target.id, passwordTarget(target));
            }
            state.statuses[target.id] = {
              status: "running",
              tunnelMode: target.tunnelMode ?? "standard",
              flowControl: target.tunnelMode === "autoRelease" ? target.flowControl : null,
              activeEndpoint: {
                id: target.id,
                localProxyHost: target.localProxyHost,
                localProxyPort: target.localProxyPort,
                localProxyProtocol: target.localProxyProtocol,
                sshHost: target.sshHost,
                sshPort: target.sshPort,
                sshUser: target.sshUser,
                remoteBindHost: target.remoteBindHost,
                remoteProxyPort: target.remoteProxyPort,
                allowUnverifiedProxy: target.allowUnverifiedProxy ?? false,
              },
              detail: `${target.name} SSH 反向隧道已启动，pid=42`,
              pid: 42,
              lastConnectedAt: Date.now() - 84_000,
            };
            return state.statuses[target.id];
          }
          case "stop_tunnel":
            await waitForTestHold("holdStop", "releaseStop");
            state.statuses[String(args.profileId)] = {
              status: "stopped",
              detail: "SSH 反向隧道已停止，pid=42",
              pid: null,
            };
            return state.statuses[String(args.profileId)];
          case "export_tunnel_logs":
            window.__SSHNET_TEST_CONTROLS__!.lastExportFilter = args.filter;
            state.appEvents.push({
              id: state.appEvents.length + 1,
              timestampMs: Date.now(),
              level: "INFO",
              category: "logs",
              title: "日志已导出",
              message: "已导出 2 行日志，脱敏 1 处。",
              profileId: null,
            });
            emitTauriEvent("sshnet-event", state.appEvents[state.appEvents.length - 1]);
            return {
              path: "C:\\Users\\user\\AppData\\Roaming\\sshnet\\logs\\exports\\test.log",
              directory: "C:\\Users\\user\\AppData\\Roaming\\sshnet\\logs\\exports",
              lineCount: 2,
              redactionCount: 1,
              detail: "已导出脱敏日志。",
            };
          case "preview_tunnel_logs":
            window.__SSHNET_TEST_CONTROLS__!.lastPreviewFilter = args.filter;
            return {
              lineCount: 2,
              redactionCount: 1,
              previewLines: [
                "1 [ERROR] ssh_stderr profile=<profile-name> Office error",
                "2 [INFO] app SSHNet Share started",
              ],
            };
          case "get_log_storage_info":
            return {
              logDir: "C:\\Users\\user\\AppData\\Roaming\\sshnet\\logs",
              currentFile: "C:\\Users\\user\\AppData\\Roaming\\sshnet\\logs\\current.jsonl",
              totalBytes: 1536,
              fileCount: 3,
            };
          case "export_diagnostic_bundle": {
            window.__SSHNET_TEST_CONTROLS__!.diagnosticBundleExportCount =
              (window.__SSHNET_TEST_CONTROLS__!.diagnosticBundleExportCount ?? 0) + 1;
            const event = {
              id: state.appEvents.length + 1,
              timestampMs: Date.now(),
              level: "INFO" as const,
              category: "diagnostics",
              title: "诊断包已导出",
              message: "诊断包已保存到本地，不会自动上传。",
              profileId: null,
            };
            state.appEvents.push(event);
            emitTauriEvent("sshnet-event", event);
            return {
              path: "C:\\Users\\user\\AppData\\Roaming\\sshnet\\logs\\diagnostics\\sshnet-diagnostic-test.zip",
              directory: "C:\\Users\\user\\AppData\\Roaming\\sshnet\\logs\\diagnostics",
              detail: "诊断包已导出：sshnet-diagnostic-test.zip",
            };
          }
          case "plugin:autostart|is_enabled":
            return state.startOnBoot;
          case "plugin:autostart|enable":
            state.startOnBoot = true;
            return null;
          case "plugin:autostart|disable":
            state.startOnBoot = false;
            return null;
          case "get_startup_preferences":
            return clone(state.startupPreferences);
          case "set_startup_preferences":
            state.startupPreferences = clone(args.preferences);
            window.__SSHNET_TEST_CONTROLS__!.lastStartupPreferences = clone(
              state.startupPreferences,
            );
            return clone(state.startupPreferences);
          case "plugin:updater|check":
            window.__SSHNET_TEST_CONTROLS__!.updateCheckCount =
              (window.__SSHNET_TEST_CONTROLS__!.updateCheckCount ?? 0) + 1;
            return window.__SSHNET_TEST_CONTROLS__?.updateAvailable
              ? {
                  rid: 42,
                  currentVersion: packageVersion,
                  version: updateVersion,
                  date: "2026-05-19T00:00:00Z",
                  body: "Test update",
                  rawJson: {},
                }
              : null;
          case "plugin:updater|download_and_install":
            window.__SSHNET_TEST_CONTROLS__!.updateInstallCount =
              (window.__SSHNET_TEST_CONTROLS__!.updateInstallCount ?? 0) + 1;
            args.onEvent?.onmessage?.({ event: "Started", data: { contentLength: 1024 } });
            args.onEvent?.onmessage?.({ event: "Finished" });
            if (window.__SSHNET_TEST_CONTROLS__!.updateInstallError) {
              throw window.__SSHNET_TEST_CONTROLS__!.updateInstallError;
            }
            return null;
          case "restart_after_failed_install":
            window.__SSHNET_TEST_CONTROLS__!.failedInstallRestartCount =
              (window.__SSHNET_TEST_CONTROLS__!.failedInstallRestartCount ?? 0) + 1;
            if (window.__SSHNET_TEST_CONTROLS__!.failedInstallRestartError) {
              throw window.__SSHNET_TEST_CONTROLS__!.failedInstallRestartError;
            }
            return false;
          case "plugin:process|restart":
            window.__SSHNET_TEST_CONTROLS__!.restartCount =
              (window.__SSHNET_TEST_CONTROLS__!.restartCount ?? 0) + 1;
            return null;
          case "plugin:opener|reveal_item_in_dir":
            window.__SSHNET_TEST_CONTROLS__!.lastRevealedPath =
              typeof args === "string"
                ? args
                : String(
                    args.path ??
                      args.item ??
                      args.filePath ??
                      args.pathToReveal ??
                      JSON.stringify(args),
                  );
            return null;
          case "plugin:event|listen": {
            const listeners = eventListeners.get(String(args.event)) ?? new Set<number>();
            listeners.add(Number(args.handler));
            eventListeners.set(String(args.event), listeners);
            return Number(args.handler);
          }
          case "plugin:event|unlisten": {
            eventListeners.get(String(args.event))?.delete(Number(args.eventId));
            callbacks.delete(Number(args.eventId));
            return null;
          }
          default:
            throw new Error(`Unhandled mock command: ${cmd}`);
        }
      },
      transformCallback: (callback?: (event: any) => void) => {
        callbackId += 1;
        if (callback) {
          callbacks.set(callbackId, callback);
        }
        return callbackId;
      },
      unregisterCallback: (id: number) => {
        callbacks.delete(id);
        return undefined;
      },
      convertFileSrc: (filePath: string) => filePath,
      metadata: {
        currentWindow: { label: "main" },
        currentWebview: { label: "main" },
      },
    };
  }, {
    packageVersion,
    updateVersion,
    initialProfiles: [
      profile({}),
      profile({
        id: "profile-home",
        name: "Home Lab",
        localProxyPort: 1081,
        sshHost: "lab.home.local",
        remoteProxyPort: 27901,
        localProxyProtocol: "socks5",
      }),
    ],
  });
}

function profileName(page: Page, name: string) {
  return page.locator(".name-cell strong", { hasText: name });
}

test.beforeEach(async ({ page }) => {
  await installTauriMock(page);
  await page.goto("/");
  await expect(profileName(page, "Office Proxy")).toBeVisible();
});

async function reloadWithControls(page: Page, controls: { loadProfilesError?: string; holdLoad?: boolean }) {
  await page.evaluate(
    (value) => window.sessionStorage.setItem("mockControls", JSON.stringify(value)),
    controls,
  );
  await page.reload();
}

test("blocks profile changes after a failed load and recovers on retry in both languages", async ({ page }) => {
  const path = "C:\\Users\\user\\AppData\\Roaming\\sshnet\\profiles.json";
  await reloadWithControls(page, {
    loadProfilesError: `解析配置失败 ${path}：EOF while parsing a list at line 1 column 1`,
  });
  const alert = page.getByRole("alert");
  const actions = page.locator(".primary-actions button");
  const saveCount = () =>
    page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.saveProfilesCount ?? 0);

  await expect(alert).toContainText("无法加载配置");
  await expect(alert).toContainText("原配置文件未被修改");
  await expect(alert).toContainText(path);
  await expect(alert).not.toContainText("暂无配置");
  await expect(actions).toHaveCount(6);
  for (const action of await actions.all()) {
    await expect(action).toBeDisabled();
  }

  // Disabled buttons are only a visual guard. Call the handlers behind them too.
  await actions.evaluateAll(async (buttons) => {
    for (const button of buttons) {
      const key = Object.keys(button).find((name) => name.startsWith("__reactProps$"))!;
      await (button as any)[key].onClick();
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  });
  await expect(page.locator(".table-row")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeHidden();
  expect(await saveCount()).toBe(0);

  await page.locator(".window-tool-item").last().locator("button").first().click();
  await expect(page.locator(".quick-panel").getByRole("button", { name: "新建配置" })).toBeDisabled();
  await page.keyboard.press("Escape");

  await alert.getByRole("button", { name: "重试" }).click();
  await expect(alert.getByRole("button", { name: "重试" })).toBeEnabled();
  await expect(alert).toContainText(path);

  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await page.getByRole("button", { name: "Connections", exact: true }).click();
  await expect(alert).toContainText("Could not load profiles");
  await page.getByRole("button", { name: "Profiles", exact: true }).click();
  await expect(alert).toContainText("Could not load profiles");
  await expect(alert).toContainText("The original file has not been changed.");
  await expect(alert).toContainText("Could not parse the profile file");
  await expect(alert).toContainText(path);

  await page.evaluate(() => {
    const controls = window.__SSHNET_TEST_CONTROLS__!;
    controls.loadProfilesError = undefined;
    controls.holdLoad = true;
  });
  const retry = alert.getByRole("button", { name: "Retry" });
  await retry.click();
  await expect(retry).toBeDisabled();
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.releaseLoad?.());

  await expect(profileName(page, "Office Proxy")).toBeVisible();
  await expect(alert).toHaveCount(0);
  await expect(actions.first()).toBeEnabled();
  expect(await saveCount()).toBe(0);
  await page
    .locator(".table-row", { has: profileName(page, "Office Proxy") })
    .getByRole("button", { name: "Move down", exact: true })
    .click();
  await expect.poll(() =>
    page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.map((item) => item.id)),
  ).toEqual(["profile-home", "profile-office"]);
  expect(await saveCount()).toBe(1);
});

test("waits for the first profile load without showing an error or an empty list", async ({ page }) => {
  await reloadWithControls(page, { holdLoad: true });
  await expect
    .poll(() => page.evaluate(() => Boolean(window.__SSHNET_TEST_CONTROLS__?.releaseLoad)))
    .toBe(true);
  const create = page.locator(".primary-actions .accent-button");
  await expect(create).toBeDisabled();
  await expect(page.locator(".profiles-empty")).toHaveCount(0);

  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.releaseLoad?.());
  await expect(profileName(page, "Office Proxy")).toBeVisible();
  await expect(create).toBeEnabled();
  await expect(page.getByRole("alert")).toHaveCount(0);
});

test("keeps profile actions scoped to workspace pages", async ({ page }) => {
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeHidden();

  await profileName(page, "Office Proxy").click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();

  await page.getByRole("button", { name: "日志" }).click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeHidden();
  await expect(page.getByRole("button", { name: "新建配置" })).toBeHidden();
  await expect(page.getByRole("button", { name: "清空" })).toBeVisible();

  await page.getByRole("button", { name: "设置" }).click();
  await expect(page.getByRole("heading", { name: "语言设置" })).toBeVisible();
  await expect(page.getByRole("button", { name: "新建配置" })).toBeHidden();
});

test("hides profile management toolbar on the connections page", async ({ page }) => {
  await page.getByRole("button", { name: "活动连接" }).click();

  await expect(page.locator(".top-tabs button", { hasText: "活动连接" })).toHaveClass(/active/);
  const topology = page.locator(".connection-topology");
  await expect(topology).toContainText("本地代理");
  await expect(topology).toContainText("活动隧道");
  await expect(topology).toContainText("SSH 服务器");
  await expect(topology).toContainText("0 个");
  await expect(topology).toContainText("0 台");
  await expect(page.locator(".table-head")).toContainText("连接时长");
  await expect(page.locator(".table-head")).not.toContainText("最后连接");
  await expect(page.locator(".config-table .check-cell")).toHaveCount(0);
  await expect(page.locator(".table-footer")).not.toContainText("已选择");
  await expect(page.locator(".action-row .primary-actions")).toHaveCount(0);
  await expect(page.locator(".action-row .search-tools")).toBeVisible();
  await expect(page.locator(".profiles-empty").getByRole("button", { name: "前往配置列表" })).toBeVisible();
  await expect(page.locator(".action-row").getByRole("button", { name: "新建配置" })).toHaveCount(0);
  await expect(page.locator(".action-row").getByRole("button", { name: "启动" })).toHaveCount(0);
  await expect(page.locator(".action-row").getByRole("button", { name: "停止" })).toHaveCount(0);
  await expect(page.locator(".action-row").getByRole("button", { name: "编辑" })).toHaveCount(0);
  await expect(page.locator(".action-row").getByRole("button", { name: "复制" })).toHaveCount(0);
  await expect(page.locator(".action-row").getByRole("button", { name: "删除" })).toHaveCount(0);
});

test("creates profiles from the more menu and returns to the profiles page", async ({ page }) => {
  await page.getByRole("button", { name: "活动连接" }).click();
  await expect(page.locator(".top-tabs button", { hasText: "活动连接" })).toHaveClass(/active/);
  await page.getByPlaceholder("搜索配置 (Ctrl+F)").fill("no-match");

  await page.locator(".window-tool-item").last().locator("button").first().click();
  await page.locator(".quick-panel").getByRole("button", { name: "新建配置" }).click();

  await expect(page.locator(".top-tabs button", { hasText: "配置列表" })).toHaveClass(/active/);
  await expect(page.getByPlaceholder("搜索配置 (Ctrl+F)")).toHaveValue("");
  await expect(profileName(page, "新建配置 3")).toBeVisible();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();
});

test("keeps the create button horizontal in narrow editor layouts", async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 760 });
  await profileName(page, "Office Proxy").click();

  const createButton = page.locator(".action-row").getByRole("button", { name: "新建配置" });
  await expect(createButton).toBeVisible();
  await expect(createButton).toHaveCSS("white-space", "nowrap");

  const box = await createButton.boundingBox();
  expect(box).not.toBeNull();
  expect(box!.width).toBeGreaterThan(box!.height * 2);
});

test("switches language and color mode without leaking Chinese labels", async ({ page }) => {
  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await expect(page.getByRole("button", { name: "Profiles" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Default Profile Settings" })).toBeVisible();
  await expect(page.getByText("语言设置")).toBeHidden();

  await page.getByRole("button", { name: /Light/ }).click();
  await expect(page.locator("main.app-frame")).toHaveClass(/theme-light/);

  await page.getByRole("button", { name: /Dark/ }).click();
  await expect(page.locator("main.app-frame")).toHaveClass(/theme-dark/);
});

test("configures silent launch at startup", async ({ page }) => {
  await page.getByRole("button", { name: "设置" }).click();
  const behaviorSection = page.locator(".settings-section", {
    has: page.getByRole("heading", { name: "应用行为" }),
  });
  const startRow = behaviorSection.locator(".settings-toggle-row").nth(0);
  const silentRow = behaviorSection.locator(".settings-toggle-row").nth(1);

  await expect(startRow).toContainText("恢复符合自动重连条件的隧道");
  await expect(silentRow).toContainText("开机静默启动");
  await expect(silentRow).toContainText("只保留托盘入口");
  const silentSwitch = silentRow.locator(".switch-button");
  await expect(silentSwitch).toHaveAttribute("aria-checked", "true");
  await expect(silentSwitch).toBeDisabled();

  await startRow.locator(".switch-button").click();
  await expect(startRow.locator(".switch-button")).toHaveAttribute("aria-checked", "true");
  await expect(silentSwitch).toBeEnabled();

  await silentSwitch.click();
  await expect
    .poll(() => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.lastStartupPreferences))
    .toEqual({ silentStartOnBoot: false });
  await expect(silentSwitch).toHaveAttribute("aria-checked", "false");
});

test("does not offer Pageant authentication in profile or settings controls", async ({ page }) => {
  await page.locator(".top-tabs button").nth(3).click();
  await expect(page.locator('option[value="pageant"]')).toHaveCount(0);

  await page.locator(".top-tabs button").first().click();
  await profileName(page, "Office Proxy").click();
  await expect(page.locator('option[value="pageant"]')).toHaveCount(0);
});

test("displays the complete version shared by the frontend, Tauri and Rust", async ({ page }) => {
  const npmLock = JSON.parse(readFileSync("package-lock.json", "utf8"));
  expect(npmLock.version).toBe(packageVersion);
  expect(npmLock.packages[""].version).toBe(packageVersion);
  expect(JSON.parse(readFileSync("src-tauri/tauri.conf.json", "utf8")).version).toBe(packageVersion);
  for (const file of ["Cargo.toml", "Cargo.lock"]) {
    const manifest = readFileSync(`src-tauri/${file}`, "utf8");
    expect(manifest.match(/name = "sshnet-share"\s+version = "([^"]+)"/)?.[1]).toBe(packageVersion);
  }
  await page.locator(".window-tool-item").nth(1).getByRole("button").click();
  await expect(page.locator(".help-panel")).toContainText(`版本: ${packageVersion}`);
});

test("checks for updates and installs only after user confirmation", async ({ page }) => {
  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.updateAvailable = true;
  });

  await page.getByRole("button", { name: "设置" }).click();
  const settings = page.locator(".settings-page");
  await settings.getByRole("button", { name: "检查更新" }).click();
  await expect(settings).toContainText(`发现 ${updateVersion}`);
  await expect(settings).toContainText(`当前版本 ${packageVersion}`);
  await expect
    .poll(() => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.updateInstallCount ?? 0))
    .toBe(0);

  await page.locator(".window-tool-item").first().getByRole("button").click();
  await expect(page.locator(".notifications-panel")).toContainText("发现新版本");
  await page.keyboard.press("Escape");

  await settings.getByRole("button", { name: "下载并安装" }).click();
  await expect
    .poll(() => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.updateInstallCount ?? 0))
    .toBe(1);
  await expect
    .poll(() => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.restartCount ?? 0))
    .toBe(1);
  expect(await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.failedInstallRestartCount ?? 0)).toBe(0);
});

test("lets the backend bring the app back after a failed installer start and keeps the error", async ({ page }) => {
  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.updateAvailable = true;
    window.__SSHNET_TEST_CONTROLS__!.updateInstallError = "installer start failed";
  });
  const restartRequests = () =>
    page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.failedInstallRestartCount ?? 0);

  await page.getByRole("button", { name: "设置" }).click();
  const settings = page.locator(".settings-page");
  const install = settings.getByRole("button", { name: "下载并安装" });
  await settings.getByRole("button", { name: "检查更新" }).click();
  await expect(install).toBeEnabled();
  expect(await restartRequests()).toBe(0);

  await install.click();
  await expect.poll(restartRequests).toBe(1);
  await expect(install).toBeEnabled();
  await expect(settings).toContainText("安装更新失败：installer start failed");

  // The original error stays visible even if the backend cannot answer.
  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.failedInstallRestartError = "restart failed";
  });
  await install.click();
  await expect.poll(restartRequests).toBe(2);
  await expect(install).toBeEnabled();
  await expect(settings).toContainText("安装更新失败：installer start failed");
  await expect(settings).not.toContainText("restart failed");
  expect(await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.restartCount ?? 0)).toBe(0);
});

test("toggles runtime log dock visibility and expansion", async ({ page }) => {
  const dock = page.locator(".log-dock");
  await expect(dock).toBeVisible();
  await expect(dock).toContainText("SSHNet Share started");
  await expect(dock.locator(".compact-controls")).toBeVisible();
  await expect(dock.locator(".compact-filter-group select")).toHaveValue("all");
  await expect(dock.locator(".compact-filter-group .level-filter button")).toHaveText([
    "INFO",
    "WARN",
    "ERROR",
  ]);
  await expect(dock.locator(".compact-action-group button")).toHaveCount(3);
  await expect(dock.locator(".compact-action-group button").nth(1)).toBeDisabled();
  await expect(dock.getByRole("button", { name: "预览导出" })).toHaveCount(0);
  await expect(dock.locator(".log-date-filter")).toHaveCount(0);

  await dock.locator(".compact-action-group button").first().click();
  await expect
    .poll(() => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.lastExportFilter))
    .toEqual({
      levels: ["INFO", "WARN", "ERROR"],
      profileId: null,
      source: null,
      fromTimestampMs: null,
      toTimestampMs: null,
    });
  await expect(dock.locator(".compact-action-group button").nth(1)).toBeEnabled();
  await dock.locator(".compact-action-group button").nth(1).click();
  await expect
    .poll(() => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.lastRevealedPath ?? ""))
    .toContain("test.log");

  await dock.getByRole("button", { name: "隐藏" }).click();
  await expect(page.getByRole("button", { name: "显示运行日志" })).toBeVisible();
  await expect(dock).toBeHidden();

  await page.getByRole("button", { name: "显示运行日志" }).click();
  await dock.getByRole("button", { name: "展开" }).click();
  await expect(dock.getByRole("button", { name: "收起" })).toBeVisible();
});

test("updates tunnel status and runtime logs from backend events", async ({ page }) => {
  const officeRow = page.locator(".table-row", {
    has: page.locator(".name-cell strong", { hasText: "Office Proxy" }),
  });

  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__?.emitTauriEvent?.("sshnet-status-changed", {
      profileId: "profile-office",
      status: {
        status: "running",
        detail: "event tunnel running",
        pid: 77,
        lastConnectedAt: Date.now() - 15_000,
      },
    });
    window.__SSHNET_TEST_CONTROLS__?.emitTauriEvent?.("sshnet-log-entry", {
      id: 99,
      timestampMs: Date.now(),
      level: "ERROR",
      source: "ssh_stderr",
      profileId: "profile-office",
      message: "event pushed stderr line",
    });
  });

  await expect(officeRow.locator(".status-cell")).toHaveClass(/running/);
  await expect(page.locator(".log-dock")).toContainText("event pushed stderr line");
});

test("shows local app events in the notification center", async ({ page }) => {
  const notificationButton = page.locator(".window-tool-item").first().getByRole("button");

  await notificationButton.click();
  await expect(page.locator(".notifications-panel")).toContainText("暂时没有事件。");

  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__?.emitTauriEvent?.("sshnet-event", {
      id: 99,
      timestampMs: Date.now(),
      level: "WARN",
      category: "tray",
      title: "托盘启动失败",
      message: "请查看运行日志获取详情。",
      profileId: null,
    });
  });

  await expect(page.locator(".notifications-panel")).toContainText("托盘启动失败");
  await expect(page.locator(".notifications-panel")).toContainText("请查看运行日志获取详情。");
});

test("highlights a repeated helper failure and identifies the profile until read", async ({ page }) => {
  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.emitTauriEvent?.("sshnet-event", {
    id: 123,
    timestampMs: Date.now(),
    level: "WARN",
    category: "tunnel",
    title: "自动释放助手持续不可用",
    message: "连续三次无法启动远端助手，仍将自动重试。请检查服务器的 Python 3 环境、命令执行权限和运行日志。",
    profileId: "profile-office",
  }));
  const bell = page.locator(".window-tool-item").first().getByRole("button").first();
  await expect(bell).toHaveClass(/has-unread-warning/);
  await bell.click();
  await expect(page.locator(".notifications-panel")).toContainText("Auto-release helper still unavailable");
  await expect(page.locator(".notifications-panel")).toContainText("Office Proxy");
  await expect(page.locator(".notifications-panel")).toContainText("Retries will continue");
  await expect(bell).not.toHaveClass(/has-unread-warning/);
});

test("exports a local diagnostic bundle from the help panel", async ({ page }) => {
  await page.locator(".window-tool-item").nth(1).getByRole("button").click();

  const helpPanel = page.locator(".help-panel");
  await expect(helpPanel).toContainText("诊断包");
  await expect(helpPanel).toContainText("不会自动上传");

  await helpPanel.getByRole("button", { name: "导出诊断包" }).click();
  await expect
    .poll(() =>
      page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.diagnosticBundleExportCount ?? 0),
    )
    .toBe(1);
  await expect(helpPanel).toContainText("sshnet-diagnostic-test.zip");

  await helpPanel.getByRole("button", { name: "在文件管理器中定位" }).click();
  await expect
    .poll(() => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.lastRevealedPath ?? ""))
    .toContain("sshnet-diagnostic-test.zip");
});

test("filters logs by profile and level before exporting", async ({ page }) => {
  await page.getByRole("button", { name: "日志" }).click();
  const logPage = page.locator(".log-page");

  await expect(logPage.getByText("SSHNet Share started")).toBeVisible();
  await expect(logPage.getByText("Home warning")).toBeVisible();
  await expect(logPage.getByText("Office error")).toBeVisible();

  await logPage.getByRole("button", { name: "INFO" }).click();
  await logPage.getByRole("button", { name: "WARN" }).click();
  await expect(logPage.getByText("Home warning")).toBeHidden();
  await expect(logPage.getByText("Office error")).toBeVisible();

  await logPage.getByLabel("配置过滤").selectOption("profile-home");
  await expect(logPage.getByText("Office error")).toBeHidden();

  await logPage.getByRole("button", { name: "导出", exact: true }).click();
  await expect
    .poll(() => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.lastExportFilter))
    .toEqual({
      levels: ["ERROR"],
      profileId: "profile-home",
      source: null,
      fromTimestampMs: null,
      toTimestampMs: null,
    });

  await logPage.getByLabel("配置过滤").selectOption("app");
  await logPage.getByLabel("起始时间").fill("2026-05-19T10:00");
  await logPage.getByLabel("结束时间").fill("2026-05-19T11:00");
  await logPage.getByRole("button", { name: "预览导出" }).click();
  await expect(logPage.getByText("导出预览")).toBeVisible();
  await expect(logPage.getByText("匹配 2 行，已脱敏 1 处。")).toBeVisible();
  await expect(logPage.getByText("Office error")).toBeVisible();
  const previewFilter = await page.evaluate(
    () => window.__SSHNET_TEST_CONTROLS__?.lastPreviewFilter,
  );
  expect(previewFilter?.levels).toEqual(["ERROR"]);
  expect(previewFilter?.profileId).toBeNull();
  expect(previewFilter?.source).toBe("app");
  expect(typeof previewFilter?.fromTimestampMs).toBe("number");
  expect(typeof previewFilter?.toTimestampMs).toBe("number");

  await logPage.getByRole("button", { name: "导出", exact: true }).click();
  await expect
    .poll(() => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.lastExportFilter))
    .toMatchObject({
      levels: ["ERROR"],
      profileId: null,
      source: "app",
    });
  await expect(logPage.getByText("日志目录：1.5 KB，3 个文件")).toBeVisible();

  await logPage.getByLabel("配置过滤").selectOption("all");
  await logPage.getByRole("button", { name: "INFO" }).click();
  await logPage.getByRole("button", { name: "WARN" }).click();
  await page.locator(".top-tabs").getByRole("button", { name: "配置列表", exact: true }).click();
  const dock = page.locator(".log-dock");
  await expect(dock).toContainText("SSHNet Share started");
  await expect(dock).toContainText("Home warning");
  await expect(dock).toContainText("Office error");

  await page.locator(".window-tool-item").first().getByRole("button").click();
  await expect(page.locator(".notifications-panel")).toContainText("日志已导出");
});

test("confirms before clearing runtime logs", async ({ page }) => {
  await page.getByRole("button", { name: "日志" }).click();
  const logPage = page.locator(".log-page");
  await expect(logPage.getByText("Office error")).toBeVisible();

  await logPage.getByRole("button", { name: "清空", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "清空当前运行日志？" });
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "取消" }).click();
  await expect(logPage.getByText("Office error")).toBeVisible();
  await expect
    .poll(() => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.clearLogCount ?? 0))
    .toBe(0);

  await logPage.getByRole("button", { name: "清空", exact: true }).click();
  await page.getByRole("button", { name: "清空日志" }).click();
  await expect
    .poll(() => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.clearLogCount ?? 0))
    .toBe(1);
});

test("applies default settings to newly created profiles", async ({ page }) => {
  await page.getByRole("button", { name: "设置" }).click();

  await page.getByLabel("默认本地端口").fill("3456");
  await page.getByLabel("默认代理模式").selectOption("socks5");
  await page.getByLabel("默认 SSH 端口").fill("2022");
  await page.getByLabel("默认认证方式").selectOption("agent");
  await page.getByLabel("默认连接超时").fill("12");
  await page.getByRole("switch", { name: /默认启用自动重连/ }).click();
  await expect(page.getByText(/手动停止的隧道不会恢复/)).toBeVisible();
  await expect(page.getByText(/前 3 次按设定间隔重试/)).toContainText("超过 60 秒时保持不变");
  await page.getByLabel("默认重连间隔").fill("18");
  await page.getByLabel("默认 NO_PROXY").fill("localhost,10.0.0.0/8");

  await page.getByRole("button", { name: "配置列表" }).click();
  await page.getByRole("button", { name: "新建配置" }).click();

  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();
  await expect(page.getByLabel("本地端口")).toHaveValue("3456");
  await expect(page.getByRole("button", { name: "标准" })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByLabel("SSH 端口", { exact: true })).toHaveValue("2022");
  await expect(page.getByLabel("远端端口")).toBeVisible();

  await page.getByRole("button", { name: "高级选项" }).click();
  await expect(page.getByLabel("代理模式")).toHaveValue("socks5");
  await expect(page.getByLabel("SSH 认证方式")).toHaveValue("agent");
  await expect(page.getByLabel("连接超时")).toHaveValue("12");
  await expect(page.getByLabel("重连间隔")).toHaveValue("18");
  await expect(page.getByLabel("NO_PROXY")).toHaveValue("localhost,10.0.0.0/8");
});

test("applies SSH config hosts into the profile editor", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();

  await page.locator(".host-combo select").selectOption("office-via-config");
  await expect(page.locator(".host-combo input")).toHaveValue("ssh.config.example.com");
  await expect(page.getByLabel("SSH 端口")).toHaveValue("2222");
  await expect(page.getByLabel("SSH 用户")).toHaveValue("deploy");
  await page.getByRole("button", { name: "高级选项" }).click();
  await expect(page.getByLabel("SSH 密钥路径")).toHaveValue("C:\\Users\\user\\.ssh\\config_key");
});

test("selects a private key file from the editor", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  await page.getByRole("button", { name: "高级选项" }).click();

  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.dialogOpenResult = "C:\\Users\\user\\.ssh\\picked_key";
  });
  await page.getByRole("button", { name: "浏览" }).click();

  await expect(page.getByLabel("SSH 密钥路径")).toHaveValue("C:\\Users\\user\\.ssh\\picked_key");
  await expect(page.getByRole("button", { name: "保存" })).toBeEnabled();
  await expect(page.getByText("-i C:\\Users\\user\\.ssh\\picked_key")).toBeVisible();
});

test("blocks saving and starting invalid profile edits", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();

  await page.getByLabel("服务器 Host").fill("");
  await expect(page.getByText("服务器 Host 不能为空。")).toBeVisible();
  await expect(page.getByRole("button", { name: "保存" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "启动该配置" }).first()).toBeDisabled();

  await page.getByLabel("服务器 Host").fill("office.example.com");
  await page.getByLabel("远端端口").fill("80");
  await expect(page.getByText("远端端口必须在 1024-65535 范围内。")).toBeVisible();
  await expect(page.getByRole("button", { name: "保存" })).toBeDisabled();

  await page.getByLabel("远端端口").fill("27890");
  await expect(page.getByText("远端端口必须在 1024-65535 范围内。")).toBeHidden();
  await expect(page.getByRole("button", { name: "保存" })).toBeEnabled();
});

test("allows profiles to share the same local proxy port", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();

  await page.getByLabel("本地端口").fill("1081");

  await expect(page.getByRole("alert")).toBeHidden();
  await expect(page.getByText("本地端口已被 Home Lab 使用。")).toBeHidden();
  await expect(page.getByRole("button", { name: "保存" })).toBeEnabled();
  await expect(page.getByRole("button", { name: "启动该配置" }).first()).toBeEnabled();

  await page.getByRole("button", { name: "保存" }).click();
  await expect
    .poll(() =>
      page.evaluate(
        () =>
          window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.find(
            (profile) => profile.id === "profile-office",
          )?.localProxyPort,
      ),
    )
    .toBe(1081);
});

test("blocks remote port conflicts on the same SSH server", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();

  await page.getByLabel("服务器 Host").fill("LAB.HOME.LOCAL");
  await page.getByLabel("远端端口").fill("27901");

  await expect(page.getByRole("alert")).toHaveText("该服务器的远端端口已被 Home Lab 使用。");
  await expect(page.getByRole("button", { name: "保存" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "启动该配置" }).first()).toBeDisabled();

  await page.getByLabel("远端端口").fill("27902");
  await expect(page.getByRole("alert")).toBeHidden();
  await expect(page.getByRole("button", { name: "保存" })).toBeEnabled();
});

test("scans and trusts host keys from the editor", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  await expect(page.getByText("尚未信任该服务器 Host Key。")).toBeVisible();

  await page.getByRole("button", { name: "扫描指纹" }).click();
  await expect(page.getByText(/SHA256:testFingerprint/)).toBeVisible();

  await page.getByRole("button", { name: "信任扫描结果" }).click();
  await expect(page.getByText("已信任 1 条当前服务器 Host Key。")).toBeVisible();
});

test("confirms host key replacement before trusting scanned keys", async ({ page }) => {
  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.hostKeyTrustAction = "replace";
  });
  await profileName(page, "Office Proxy").click();

  await page.getByRole("button", { name: "扫描指纹" }).click();
  await expect(page.getByText(/SHA256:testFingerprint/)).toBeVisible();

  await page.getByRole("button", { name: "替换 Host Key" }).click();
  const dialog = page.getByRole("dialog", { name: /替换 office\.example\.com:22/ });
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "取消" }).click();
  await expect
    .poll(() =>
      page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.trustHostKeyRequests?.length ?? 0),
    )
    .toBe(0);

  await page.getByRole("button", { name: "替换 Host Key" }).click();
  await dialog.getByRole("button", { name: "替换 Host Key" }).click();
  await expect
    .poll(() =>
      page.evaluate(
        () => window.__SSHNET_TEST_CONTROLS__?.trustHostKeyRequests?.at(-1)?.allowReplace,
      ),
    )
    .toBe(true);
});

test("renders selected profile checks with a checked state", async ({ page }) => {
  const homeSelection = page.getByRole("button", { name: "选择 Home Lab" });
  await expect(homeSelection).not.toHaveClass(/checked/);

  await homeSelection.click();
  await expect(homeSelection).toHaveClass(/checked/);
  await expect(page.getByText("已选择：1 个")).toBeVisible();
});

test("deletes only checked profiles", async ({ page }) => {
  await page.getByRole("button", { name: "选择 Home Lab" }).click();
  await page.getByRole("button", { name: "删除", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "删除 1 个配置？" });
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "取消" }).click();

  await expect(profileName(page, "Office Proxy")).toBeVisible();
  await expect(profileName(page, "Home Lab")).toBeVisible();

  await page.getByRole("button", { name: "删除", exact: true }).click();
  await page.getByRole("button", { name: "删除配置" }).click();

  await expect(profileName(page, "Office Proxy")).toBeVisible();
  await expect(profileName(page, "Home Lab")).toBeHidden();
  await expect(page.getByText("共 1 项配置")).toBeVisible();
  await expect(page.getByText("已选择：0 个")).toBeVisible();
});

test("does not recreate a default profile after deleting every profile", async ({ page }) => {
  await page.locator(".table-body .check-cell").nth(0).click();
  await page.locator(".table-body .check-cell").nth(1).click();
  await page.locator(".primary-actions button").nth(5).click();
  await page.locator(".confirm-dialog .danger-button").click();

  await expect(profileName(page, "Office Proxy")).toBeHidden();
  await expect(profileName(page, "Home Lab")).toBeHidden();
  await expect(page.locator(".table-body .table-row")).toHaveCount(0);
  await expect(page.locator(".profiles-empty .empty-state-action")).toBeVisible();

  const savedProfiles = await page.evaluate(
    () => window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles ?? null,
  );
  expect(savedProfiles).toEqual([]);
});

test("reorders profiles with the move buttons and persists the new order", async ({ page }) => {
  const rowNames = page.locator(".table-body .name-cell strong");
  await expect(rowNames.first()).toHaveText("Office Proxy");
  await expect(rowNames.nth(1)).toHaveText("Home Lab");

  const officeRow = page.locator(".table-row", {
    has: page.locator(".name-cell strong", { hasText: "Office Proxy" }),
  });
  await officeRow.getByRole("button", { name: "下移", exact: true }).click();

  await expect(rowNames.first()).toHaveText("Home Lab");
  await expect(rowNames.nth(1)).toHaveText("Office Proxy");

  await expect
    .poll(() =>
      page.evaluate(
        () => window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.map((item) => item.id) ?? null,
      ),
    )
    .toEqual(["profile-home", "profile-office"]);
});

test("reorders profiles by dragging the handle and persists the new order", async ({ page }) => {
  const rowNames = page.locator(".table-body .name-cell strong");
  await expect(rowNames.first()).toHaveText("Office Proxy");
  await expect(rowNames.nth(1)).toHaveText("Home Lab");

  const officeRow = page.locator(".table-row", {
    has: page.locator(".name-cell strong", { hasText: "Office Proxy" }),
  });
  const homeRow = page.locator(".table-row", {
    has: page.locator(".name-cell strong", { hasText: "Home Lab" }),
  });

  await officeRow.locator(".drag-handle").dragTo(homeRow);

  await expect(rowNames.first()).toHaveText("Home Lab");
  await expect(rowNames.nth(1)).toHaveText("Office Proxy");

  await expect
    .poll(() =>
      page.evaluate(
        () => window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.map((item) => item.id) ?? null,
      ),
    )
    .toEqual(["profile-home", "profile-office"]);
});

test("disables move-up on the first profile and move-down on the last", async ({ page }) => {
  const officeRow = page.locator(".table-row", {
    has: page.locator(".name-cell strong", { hasText: "Office Proxy" }),
  });
  const homeRow = page.locator(".table-row", {
    has: page.locator(".name-cell strong", { hasText: "Home Lab" }),
  });

  await expect(officeRow.getByRole("button", { name: "上移", exact: true })).toBeDisabled();
  await expect(officeRow.getByRole("button", { name: "下移", exact: true })).toBeEnabled();
  await expect(homeRow.getByRole("button", { name: "下移", exact: true })).toBeDisabled();
  await expect(homeRow.getByRole("button", { name: "上移", exact: true })).toBeEnabled();
});

test("disables reordering while searching", async ({ page }) => {
  const officeRow = page.locator(".table-row", {
    has: page.locator(".name-cell strong", { hasText: "Office Proxy" }),
  });
  await expect(officeRow.getByRole("button", { name: "下移", exact: true })).toBeEnabled();
  await expect(officeRow.locator(".drag-handle")).toBeEnabled();

  await page.getByPlaceholder("搜索配置 (Ctrl+F)").fill("Office");

  await expect(officeRow.getByRole("button", { name: "下移", exact: true })).toBeDisabled();
  await expect(officeRow.locator(".drag-handle")).toBeDisabled();
});

test("keeps toolbar actions scoped to checked profiles", async ({ page }) => {
  const start = page.getByRole("button", { name: "启动", exact: true });
  const stop = page.getByRole("button", { name: "停止", exact: true });
  const edit = page.getByRole("button", { name: "编辑", exact: true });
  const copy = page.getByRole("button", { name: "复制", exact: true });
  const deleteButton = page.getByRole("button", { name: "删除", exact: true });

  await expect(start).toBeDisabled();
  await expect(stop).toBeDisabled();
  await expect(edit).toBeDisabled();
  await expect(copy).toBeDisabled();
  await expect(deleteButton).toBeDisabled();

  await page.getByRole("button", { name: "选择 Office Proxy" }).click();
  await expect(start).toBeEnabled();
  await expect(stop).toBeEnabled();
  await expect(edit).toBeEnabled();
  await expect(copy).toBeEnabled();
  await expect(deleteButton).toBeEnabled();

  await page.getByRole("button", { name: "选择 Home Lab" }).click();
  await expect(start).toBeEnabled();
  await expect(stop).toBeEnabled();
  await expect(edit).toBeDisabled();
  await expect(copy).toBeDisabled();
  await expect(deleteButton).toBeEnabled();

  await start.click();
  await expect(page.getByRole("button", { name: "停止该配置" })).toHaveCount(2);
});

test("changes the row action from start to stop while a profile is running", async ({ page }) => {
  await page.getByRole("button", { name: "启动该配置" }).first().click();

  await expect(page.getByRole("button", { name: "停止该配置" })).toBeVisible();
  const officeRow = page.locator(".table-row", {
    has: page.locator(".name-cell strong", { hasText: "Office Proxy" }),
  });
  await expect(officeRow.locator(".status-cell strong")).toHaveText("运行中");

  await page.getByRole("button", { name: "活动连接" }).click();
  const topology = page.locator(".connection-topology");
  await expect(topology).toContainText("本地代理");
  await expect(topology).toContainText("活动隧道");
  await expect(topology).toContainText("SSH 服务器");
  await expect(topology).toContainText("1 个");
  await expect(topology).toContainText("1 台");
  await expect(page.locator(".table-head")).toContainText("连接时长");
  await expect(page.locator(".config-table .check-cell")).toHaveCount(0);
  await expect(page.locator(".table-footer")).not.toContainText("已选择");
  await expect(page.getByRole("button", { name: "选择 Office Proxy" })).toHaveCount(0);
  await expect(officeRow.locator(".connection-duration")).toContainText(/00:01:\d{2}/);

  await page.getByRole("button", { name: "配置列表" }).click();
  await page.getByRole("button", { name: "停止该配置" }).click();
  await expect(page.getByRole("button", { name: "启动该配置" }).first()).toBeVisible();
});

test("keeps legacy profiles standard and saves auto-release only for the selected profile", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  const modes = page.getByRole("group", { name: "隧道模式" });
  await expect(modes.getByRole("button", { name: "标准" })).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "高级选项" }).click();
  await expect(page.locator(".preview-block pre").first()).toContainText("ssh -N -T");
  await expect(page.locator(".preview-block pre").first()).toContainText("-R 127.0.0.1:27890");
  await expect(page.getByRole("button", { name: "复制 SSH" })).toBeVisible();
  await expect(page.locator(".preview-block").first()).toContainText("无法提供这项保护");

  await page.getByRole("button", { name: "常规" }).click();
  await modes.getByRole("button", { name: "自动释放" }).click();
  await expect(modes.getByRole("button", { name: "自动释放" })).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator("#tunnel-mode-help")).toContainText("python3（3.8+）");
  await expect(page.locator("#tunnel-mode-help")).toContainText("60 秒");
  await expect(page.locator("#tunnel-mode-help")).toContainText("无需 root");
  await expect(page.locator(".editor-panel")).toContainText("HTTP 代理 127.0.0.1:2334");
  await expect(page.locator("#tunnel-mode-help")).toContainText("高级选项中开启自动重连");
  await page.getByRole("button", { name: "高级选项" }).click();
  await expect(page.getByRole("button", { name: "复制 SSH" })).toHaveCount(0);
  await expect(page.locator(".editor-panel")).toContainText("内置 Python 助手");
  await expect(page.locator(".editor-panel")).not.toContainText("-R 127.0.0.1");
  await expect(page.locator(".preview-block pre")).toContainText("export HTTP_PROXY=http://127.0.0.1:27890");
  await expect(page.getByRole("button", { name: "复制代理" })).toBeVisible();
  await page.getByRole("switch", { name: "自动重连" }).click();
  await page.getByRole("button", { name: "保存", exact: true }).click();
  await expect.poll(() => page.evaluate(() =>
    window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.map((item) => item.tunnelMode ?? "standard"),
  )).toEqual(["autoRelease", "standard"]);
  await page.getByRole("button", { name: "常规" }).click();
  await expect(page.locator("#tunnel-mode-help")).toContainText("已开启自动重连");
  await page.getByRole("button", { name: "启动该配置" }).first().click();
  await page.getByRole("button", { name: "活动连接" }).click();
  await profileName(page, "Office Proxy").click();
  const panel = page.locator(".connection-details-panel");
  await expect(panel).toContainText("自动释放");
  await expect(panel.getByRole("button", { name: "复制 SSH 命令" })).toHaveCount(0);
  await expect(panel.getByRole("button", { name: "复制服务器代理命令" })).toBeVisible();
});

test("limits unverified HTTP proxy consent to one saved profile and target", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  const advanced = page.getByRole("button", { name: "高级选项" });
  const general = page.getByRole("button", { name: "常规" });
  const save = page.getByRole("button", { name: "保存", exact: true });
  const trust = page.getByRole("switch", { name: /允许未验证的 HTTP 代理/ });
  await advanced.click();
  await expect(trust).not.toBeChecked();
  await expect(trust).toHaveAccessibleName(/127\.0\.0\.1:2334/);
  await expect(trust).toHaveAccessibleDescription(/其他用户访问本机网页/);
  await trust.click();
  await save.click();
  await expect.poll(() => page.evaluate(() =>
    window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.map((item) => item.allowUnverifiedProxy),
  )).toEqual([true, false]);
  expect(await page.evaluate(() =>
    window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.[0].unverifiedProxyScope,
  )).toEqual({
    id: "profile-office", localProxyHost: "127.0.0.1", localProxyPort: 2334, localProxyProtocol: "http",
    sshHost: "office.example.com", sshPort: 22, sshUser: "appuser",
    remoteBindHost: "127.0.0.1", remoteProxyPort: 27890,
  });
  await general.click();
  await expect(page.locator(".proxy-trust-notice")).toContainText("127.0.0.1:2334");
  await page.getByLabel("本地端口").fill("3128");
  await expect(page.locator(".proxy-trust-notice")).toHaveCount(0);
  await advanced.click();
  await expect(trust).not.toBeChecked();
  await expect(trust).toHaveAccessibleName(/127\.0\.0\.1:3128/);
  await trust.click();
  await page.getByLabel("代理模式").selectOption("socks5");
  await expect(trust).toHaveCount(0);
  await page.getByLabel("代理模式").selectOption("http");
  await expect(trust).not.toBeChecked();
  await trust.click();
  await general.click();
  await page.getByRole("button", { name: "自动检测代理" }).click();
  await expect(page.getByLabel("本地端口")).toHaveValue("2334");
  await advanced.click();
  await expect(trust).not.toBeChecked();
  await trust.click();
  await general.click();
  await page.locator(".host-combo select").selectOption("office-via-config");
  await advanced.click();
  await expect(trust).not.toBeChecked();
  await trust.click();
  await save.click();
  await expect(page.locator(".editor-header")).toContainText("配置已同步");
  await page.getByRole("button", { name: "选择 Office Proxy" }).click();
  await page.getByRole("button", { name: "复制", exact: true }).click();
  await expect(trust).not.toBeChecked();
  await save.click();
  await expect.poll(() => page.evaluate(() =>
    window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.map((item) => item.allowUnverifiedProxy),
  )).toEqual([true, false, false]);
  expect(await page.evaluate(() =>
    window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.[2].unverifiedProxyScope,
  )).toBeNull();
});

test("does not renew a missing or mismatched proxy authorization when editing another setting", async ({ page }) => {
  const granted = profile({ allowUnverifiedProxy: true });
  const changed = profile({
    id: "profile-retargeted",
    name: "Changed Proxy",
    remoteProxyPort: 27891,
    allowUnverifiedProxy: true,
    unverifiedProxyScope: {
      id: "profile-retargeted", localProxyHost: "127.0.0.1", localProxyPort: 3128, localProxyProtocol: "http",
      sshHost: "office.example.com", sshPort: 22, sshUser: "appuser", remoteBindHost: "127.0.0.1", remoteProxyPort: 27891,
    },
  });
  await page.evaluate((profiles) => window.sessionStorage.setItem("mockProfiles", JSON.stringify(profiles)), [granted, changed]);
  await page.reload();
  await profileName(page, "Changed Proxy").click();
  await page.getByRole("button", { name: "高级选项" }).click();
  await expect(page.getByRole("switch", { name: /允许未验证的 HTTP 代理/ })).not.toBeChecked();
  await page.getByLabel("连接超时").fill("20");
  await page.getByRole("button", { name: "保存", exact: true }).click();
  await expect.poll(() => page.evaluate(() =>
    window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.map((item) =>
      [item.allowUnverifiedProxy, item.unverifiedProxyScope]),
  )).toEqual([[false, null], [false, null]]);
});

test("distinguishes unverified HTTP proxy responses from success and drops stale probes", async ({ page }) => {
  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await page.getByRole("button", { name: "Profiles", exact: true }).click();
  await profileName(page, "Office Proxy").click();
  const probe = page.getByRole("button", { name: "Probe current" });
  const result = page.locator(".editor-scroll .inline-status").first();
  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.probeResult = {
      reachable: true,
      protocol: null,
      detail: "无法验证 HTTP CONNECT 转发，已阻止共享。若代理需要认证或禁止回环连接，确认端口可信后可启用‘允许未验证的 HTTP 代理’。",
    };
  });
  await probe.click();
  await expect(result).toContainText("Sharing was blocked");
  await expect(result).not.toHaveClass(/ready/);
  await page.getByRole("button", { name: "Advanced" }).click();
  const trust = page.getByRole("switch", { name: /Allow unverified HTTP proxy at 127\.0\.0\.1:2334/ });
  await expect(trust).not.toBeChecked();
  await expect(trust).toHaveAccessibleDescription(/local web page/);
  await page.getByRole("button", { name: "General" }).click();
  await page.evaluate(() => {
    const controls = window.__SSHNET_TEST_CONTROLS__!;
    controls.holdProbe = true;
    controls.probeResult = { reachable: true, protocol: "http", detail: "已验证 HTTP CONNECT 双向转发。" };
  });
  await probe.click();
  await page.waitForFunction(() => !!window.__SSHNET_TEST_CONTROLS__?.releaseProbe);
  await page.getByLabel("Local port").fill("8123");
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseProbe?.());
  await expect(probe).toBeEnabled();
  await expect(result).toContainText("127.0.0.1:8123");
  await expect(result).not.toHaveClass(/ready/);
  await probe.click();
  await expect(result).toHaveClass(/ready/);
  await expect(result).toContainText("Verified HTTP CONNECT");
  await page.getByRole("button", { name: "Advanced" }).click();
  await page.getByRole("switch", { name: /Allow unverified HTTP proxy at 127\.0\.0\.1:8123/ }).click();
  await page.getByRole("button", { name: "General" }).click();
  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.probeResult = {
      reachable: true, protocol: "http", detail: "已允许共享未验证的 HTTP 代理，请确认该端口由可信代理使用。",
    };
  });
  await probe.click();
  await expect(result).toHaveClass(/proxy-trust-notice/);
  await expect(result).not.toHaveClass(/ready/);
  await expect(result).toContainText("unverified HTTP proxy");
});

test("validates the auto-release helper startup timeout independently of SSH", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  const advanced = page.getByRole("button", { name: "高级选项" });
  const general = page.getByRole("button", { name: "常规" });
  const save = page.getByRole("button", { name: "保存", exact: true });
  const timeout = page.getByLabel("助手启动超时");
  await advanced.click();
  await expect(timeout).toHaveCount(0);
  await general.click();
  await page.getByRole("button", { name: "自动释放", exact: true }).click();
  await advanced.click();
  await expect(timeout).toHaveValue("30");
  await expect(timeout).toHaveAccessibleDescription(/SSH 登录后.*心跳/);
  for (const invalid of ["4", "5.5", "181"]) {
    await timeout.fill(invalid);
    await expect(timeout).toHaveAttribute("aria-invalid", "true");
    await expect(page.getByRole("alert")).toContainText("5–180 秒之间的整数");
    await expect(save).toBeDisabled();
    await expect(page.getByRole("button", { name: "启动该配置" }).first()).toBeDisabled();
  }
  await general.click();
  await page.getByRole("button", { name: "标准", exact: true }).click();
  await expect(save).toBeEnabled();
  await page.getByRole("button", { name: "自动释放", exact: true }).click();
  await advanced.click();
  await expect(timeout).toHaveValue("30");
  for (const valid of ["5", "180"]) {
    await timeout.fill(valid);
    await expect(save).toBeEnabled();
  }
  await expect(page.getByLabel("连接超时")).toHaveValue("10");
  await save.click();
  await expect.poll(() => page.evaluate(() =>
    window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.map((item) => item.helperStartupTimeoutSeconds),
  )).toEqual([180, 30]);
});

test("saves the chosen flow control per automatic tunnel and shows the actual running mode", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  const advanced = page.getByRole("button", { name: "高级选项" });
  const flow = page.getByRole("combobox", { name: "流量控制" });
  await advanced.click();
  await expect(flow).toHaveCount(0);
  await page.getByRole("button", { name: "常规" }).click();
  await page.getByRole("button", { name: "自动释放", exact: true }).click();
  await expect(flow).toHaveCount(0);
  const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
  await row.getByRole("button", { name: "启动该配置" }).click();
  await expect(row.locator(".status-cell")).toHaveClass(/running/);
  await advanced.click();
  await expect(flow).toHaveValue("stable");
  await expect(flow).toHaveAccessibleDescription(/每个方向.*256 KiB/);
  await flow.selectOption("throughput");
  await expect(flow).toHaveAccessibleDescription(/1 MiB.*带宽骤降.*提前释放/);
  await expect(page.locator("#flow-control-help")).toHaveClass(/flow-control-warning/);
  await flow.selectOption("weakNetwork");
  await expect(flow).toHaveAccessibleDescription(/128 KiB.*仍可能超时/);
  await expect(page.locator("#flow-control-help")).not.toHaveClass(/flow-control-warning/);
  await page.getByRole("button", { name: "保存", exact: true }).click();
  await expect.poll(() => page.evaluate(() =>
    window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.map((item) => item.flowControl),
  )).toEqual(["weakNetwork", "stable"]);
  await expect(page.locator(".editor-actions")).toContainText(/仍使用.*稳定优先.*停止并重新启动该配置/);
  await expect(flow).toHaveValue("weakNetwork");
  await page.getByRole("button", { name: "活动连接" }).click();
  await profileName(page, "Office Proxy").click();
  const panel = page.locator(".connection-details-panel");
  await expect(panel).toContainText("稳定优先");
  await expect(panel).not.toContainText("弱网保护");
  await page.getByRole("button", { name: "配置列表" }).click();
  await row.getByRole("button", { name: "停止该配置" }).click();
  await row.getByRole("button", { name: "启动该配置" }).click();
  await page.getByRole("button", { name: "活动连接" }).click();
  await profileName(page, "Office Proxy").click();
  await expect(panel).toContainText("弱网保护");
  await expect(panel).not.toContainText("稳定优先");
});

test("migrates both legacy window settings to stable and retains an explicit high throughput selection", async ({ page }) => {
  const profiles = [
    profile({ tunnelMode: "autoRelease", limitInFlight: false }),
    profile({ id: "limited", name: "Limited", tunnelMode: "autoRelease", limitInFlight: true, remoteProxyPort: 27891 }),
    profile({ id: "fast", name: "Fast", tunnelMode: "autoRelease", flowControl: "throughput", remoteProxyPort: 27892 }),
  ];
  await page.evaluate((data) => window.sessionStorage.setItem("mockProfiles", JSON.stringify(data)), profiles);
  await page.reload();
  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await page.getByRole("button", { name: "Profiles", exact: true }).click();
  await profileName(page, "Fast").click();
  await page.getByRole("button", { name: "Advanced" }).click();
  const flow = page.getByRole("combobox", { name: "Flow control" });
  await expect(flow).toHaveValue("throughput");
  await expect(flow).toHaveAccessibleDescription(/1 MiB.*sudden drop.*release the tunnel/);
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect.poll(() => page.evaluate(() =>
    window.__SSHNET_TEST_CONTROLS__!.lastSavedProfiles?.map((item) =>
      [item.flowControl, "limitInFlight" in item]),
  )).toEqual([["stable", false], ["stable", false], ["throughput", false]]);
});

test("shows the actual tunnel mode until a running profile is restarted", async ({ page }) => {
  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await page.getByRole("button", { name: "Profiles", exact: true }).click();
  const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
  await row.getByRole("button", { name: "Start this profile" }).click();
  await expect(row.locator(".name-cell")).toContainText("Standard");
  await profileName(page, "Office Proxy").click();
  const modes = page.getByRole("group", { name: "Tunnel mode" });
  await modes.getByRole("button", { name: "Auto-release" }).click();
  await expect(page.locator("#tunnel-mode-help")).toContainText("60 seconds");
  await expect(page.locator("#tunnel-mode-help")).toContainText("python3 (3.8+)");
  await expect(page.locator(".mode-change-notice")).toContainText("still uses Standard");
  await expect(page.locator(".mode-change-notice")).toBeInViewport();
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.locator(".editor-header")).toContainText("Profile synced");
  await expect(row.locator(".name-cell")).toContainText("Standard");
  await expect(page.locator(".mode-change-notice")).toContainText("stop and start");
  await row.getByRole("button", { name: "Stop this profile" }).click();
  await row.getByRole("button", { name: "Start this profile" }).click();
  await expect(row.locator(".status-cell")).toHaveClass(/running/);
  await expect(row.locator(".name-cell")).toContainText("Auto-release");
  await expect(page.locator(".mode-change-notice")).toHaveCount(0);
  await modes.getByRole("button", { name: "Standard" }).click();
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.locator(".mode-change-notice")).toContainText("still uses Auto-release");
  await page.getByRole("button", { name: "Advanced" }).click();
  await expect(page.locator(".mode-change-notice")).toBeInViewport();
  await expect(page.getByRole("button", { name: "Copy SSH" })).toHaveCount(0);
  await page.getByRole("button", { name: "Connections", exact: true }).click();
  await profileName(page, "Office Proxy").click();
  const panel = page.locator(".connection-details-panel");
  await expect(panel).toContainText("still uses Auto-release");
  await expect(panel.getByRole("button", { name: "Copy SSH command" })).toHaveCount(0);
  await expect(panel.getByRole("button", { name: "Copy server proxy command" })).toBeVisible();
});

test("translates auto-release failures and retains the original error", async ({ page }) => {
  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await page.getByRole("button", { name: "Profiles", exact: true }).click();
  const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
  for (const [source, expected] of [
    ["自动释放模式需要服务器允许执行命令，并提供 Python 3.8 或更高版本的 python3。", "Python 3.8 or later"],
    ["自动释放模式无法绑定远端端口，请检查端口和账号权限。", "could not bind the remote port"],
    ["自动释放模式的远端端口已被占用，未中断现有连接。", "Existing connections were left intact"],
    ["自动释放模式未收到有效的心跳，正在关闭本次连接。", "valid heartbeat"],
    ["自动释放模式启动时 SSH 连接已中断。", "SSH connection dropped"],
    ["自动释放模式要求配置的本地代理端口和协议可用。", "configured protocol"],
    ["自动释放助手返回的启动数据无效。请检查远端 shell 启动脚本是否向标准输出写入了额外内容。", "standard output"],
    ["自动释放助手启动失败，请检查远端 Python 环境和账号权限。", "remote Python environment"],
    ["自动释放助手启动超时，请检查远端启动脚本或在高级选项中延长助手启动超时。", "increase the helper startup timeout in Advanced"],
    ["自动释放模式无法连接指定的本地代理端口，请检查代理是否已启动。", "configured local proxy port"],
    ["无法连接指定的本地代理端口，请检查代理是否已启动。", "configured local proxy port"],
    ["已允许共享未验证的 HTTP 代理，请确认该端口由可信代理使用。", "unverified HTTP proxy"],
    ["已收到 SOCKS5 握手响应。", "SOCKS5 handshake"],
    ["本地代理握手与所选协议不符，请核对代理端口和协议。", "selected protocol"],
    ["本地代理握手与所选协议不符，请核对代理端口和协议。也可在编辑配置中点击‘自动检测代理’。", "Auto-detect proxy"],
    ["无法连接指定的本地代理端口，请检查代理是否已启动，并核对端口。", "that the port is correct"],
    ["自动重连失败：自动重连已取消：配置已删除、连接目标已变更或已关闭自动重连。", "Automatic reconnect failed: Automatic reconnect was cancelled because the profile was deleted"],
    ["代理已接受连接，但未连到本机校验地址，已阻止共享，重试时将重新验证。请优先在代理软件中将 127.0.0.1 设为直连。若已确认该端口可信，也可启用‘允许未验证的 HTTP 代理’。", "makes 127.0.0.1 direct"],
    ["本地代理握手超时，3 秒内未收到完整响应。", "within 3 seconds"],
    ["本地代理握手中断，请检查代理服务。", "handshake was interrupted"],
  ]) {
    await page.evaluate((message) => {
      const controls = window.__SSHNET_TEST_CONTROLS__!;
      const status = { status: "failed", detail: message + " 原始错误：test", pid: null };
      controls.setTunnelStatus?.("profile-office", status);
      controls.emitTauriEvent?.("sshnet-status-changed", { profileId: "profile-office", status });
    }, source);
    await expect(row.locator(".status-cell")).toContainText(expected);
    await expect(row.locator(".status-cell")).toContainText("Original error: test");
  }
  for (const [prefix, expected] of [
    ["重连前暂时无法读取配置", "Could not read the saved profile before reconnecting"],
    ["记录自动恢复时暂时无法读取配置", "Could not read the saved profile while updating automatic restore"],
  ]) {
    await page.evaluate((detail) => {
      const status = { status: "failed", detail, pid: null };
      window.__SSHNET_TEST_CONTROLS__!.emitTauriEvent?.("sshnet-status-changed", { profileId: "profile-office", status });
    }, `${prefix}：读取配置失败 C:\\Data\\profiles.json：os error 32`);
    await expect(row.locator(".status-cell")).toContainText(
      `${expected}: Could not read the profile file C:\\Data\\profiles.json: os error 32`,
    );
  }
});

test("opens connection details panel instead of editor when clicking a running tunnel", async ({ page }) => {
  await page.getByRole("button", { name: "启动该配置" }).first().click();
  await expect(page.getByRole("button", { name: "停止该配置" })).toBeVisible();

  await page.getByRole("button", { name: "活动连接" }).click();

  const officeRow = page.locator(".table-row", {
    has: page.locator(".name-cell strong", { hasText: "Office Proxy" }),
  });
  await officeRow.click();

  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeHidden();

  const detailsPanel = page.locator(".connection-details-panel");
  await expect(detailsPanel).toBeVisible();
  await expect(detailsPanel.getByRole("heading", { name: "Office Proxy" })).toBeVisible();
  await expect(detailsPanel).toContainText("本地代理");
  await expect(detailsPanel).toContainText("SSH 服务器");
  await expect(detailsPanel).toContainText("远端端点");
  await expect(detailsPanel).toContainText("连接时长");
  await expect(detailsPanel).toContainText("进程 ID");
  await expect(detailsPanel.locator(".connection-duration-value")).toContainText(/00:01:\d{2}/);
  await expect(detailsPanel.getByRole("button", { name: "停止连接" })).toBeVisible();
  await expect(detailsPanel.getByRole("button", { name: "复制 SSH 命令" })).toBeVisible();
  await expect(detailsPanel.getByRole("button", { name: "复制服务器代理命令" })).toBeVisible();
  await expect(detailsPanel.getByRole("button", { name: "前往编辑配置" })).toBeVisible();
  await expect(officeRow).toHaveClass(/focused/);
});

test("quotes a private key path with special characters in the copied SSH command", async ({ page }) => {
  await page.evaluate(() => {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: async (value: string) => { window.__SSHNET_TEST_CONTROLS__!.copiedCommand = value; },
      },
    });
  });
  const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
  const save = page.getByRole("button", { name: "保存", exact: true });
  const copied = () => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.copiedCommand);
  for (const [path, argument] of [
    ["C:\\Users\\user\\.ssh\\id_test-1", "-i C:\\Users\\user\\.ssh\\id_test-1\n"],
    ["C:\\Users\\John Doe\\.ssh\\id_ed25519", '-i "C:\\Users\\John Doe\\.ssh\\id_ed25519"\n'],
    ["C:\\R&D\\id_ed25519", '-i "C:\\R&D\\id_ed25519"\n'],
    ['"C:\\Keys\\id_ed25519"', "-i C:\\Keys\\id_ed25519\n"],
    ['"C:\\My Keys\\id_ed25519"', '-i "C:\\My Keys\\id_ed25519"\n'],
  ]) {
    await profileName(page, "Office Proxy").click();
    await page.getByRole("button", { name: "高级选项" }).click();
    await page.getByLabel("SSH 密钥路径").fill(path);
    await save.click();
    await expect.poll(() => page.evaluate(() =>
      window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.[0].privateKeyPath,
    )).toBe(path);
    await row.getByRole("button", { name: "启动该配置" }).click();
    await expect(row.locator(".status-cell")).toHaveClass(/running/);
    await page.getByRole("button", { name: "活动连接" }).click();
    await row.click();
    await page.locator(".connection-details-panel").getByRole("button", { name: "复制 SSH 命令" }).click();
    await expect.poll(copied).toContain(argument);
    await page.getByRole("button", { name: "配置列表" }).click();
    await row.getByRole("button", { name: "停止该配置" }).click();
    await expect(row.getByRole("button", { name: "启动该配置" })).toBeVisible();
  }
});

test("keeps live endpoints and permissions separate from the next saved configuration", async ({ page }) => {
  await page.evaluate(() => {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: async (value: string) => { window.__SSHNET_TEST_CONTROLS__!.copiedCommand = value; },
      },
    });
  });
  const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
  const advanced = page.getByRole("button", { name: "高级选项" });
  const general = page.getByRole("button", { name: "常规" });
  const save = page.getByRole("button", { name: "保存", exact: true });
  const trust = page.getByRole("switch", { name: /允许未验证的 HTTP 代理/ });
  const notice = page.locator(".editor-actions .endpoint-change-notice");
  await profileName(page, "Office Proxy").click();
  await advanced.click();
  await trust.click();
  await row.getByRole("button", { name: "启动该配置" }).click();
  await expect(row.locator(".status-cell")).toHaveClass(/running/);
  await expect(notice).toHaveCount(0);
  await trust.click();
  await save.click();
  await expect(trust).not.toBeChecked();
  await expect(notice).toContainText("允许未验证的 HTTP 代理 · 已开启");
  await page.getByLabel("代理模式").selectOption("socks5");
  await general.click();
  await page.getByLabel("本地端口").fill("3128");
  await page.getByLabel("服务器 Host").fill("next.example.com");
  await page.getByLabel("SSH 用户").fill("nextuser");
  await page.getByLabel("SSH 端口").fill("2222");
  await page.getByLabel("远端端口").fill("29000");
  await save.click();
  await expect(row).toContainText("next.example.com");
  await expect(notice).toContainText("appuser@office.example.com:22");
  await expect(notice).toContainText("停止并重新启动该配置");

  await page.getByRole("button", { name: "活动连接" }).click();
  await page.getByPlaceholder("搜索配置 (Ctrl+F)").fill("office.example.com");
  await expect(row).toContainText("2334");
  await expect(row).toContainText("27890");
  await expect(row).toContainText("HTTP");
  await expect(row).not.toContainText("next.example.com");
  await row.click();
  const panel = page.locator(".connection-details-panel");
  await expect(panel).toContainText("127.0.0.1:2334");
  await expect(panel).toContainText("appuser@office.example.com:22");
  await expect(panel).toContainText("127.0.0.1:27890");
  await expect(panel).toContainText("允许未验证的 HTTP 代理");
  await expect(panel).toContainText("已开启");
  await expect(panel.locator(".endpoint-change-notice")).toContainText("停止并重新启动该配置");
  const copied = () => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.copiedCommand);
  await panel.getByRole("button", { name: "复制服务器代理命令" }).click();
  await expect.poll(copied).toContain("HTTP_PROXY=http://127.0.0.1:27890");
  await panel.getByRole("button", { name: "复制 SSH 命令" }).click();
  await expect.poll(copied).toContain("-R 127.0.0.1:27890:127.0.0.1:2334");
  await expect.poll(copied).toContain("appuser@office.example.com");

  await panel.getByRole("button", { name: "前往编辑配置" }).click();
  await expect(page.getByLabel("本地端口")).toHaveValue("3128");
  await expect(page.getByLabel("远端端口")).toHaveValue("29000");
  await expect(page.getByLabel("服务器 Host")).toHaveValue("next.example.com");
  await row.getByRole("button", { name: "停止该配置" }).click();
  await row.getByRole("button", { name: "启动该配置" }).click();
  await expect(row.locator(".status-cell")).toHaveClass(/running/);
  await expect(notice).toHaveCount(0);
  await page.getByRole("button", { name: "活动连接" }).click();
  await row.click();
  await expect(panel).toContainText("nextuser@next.example.com:2222");
  await expect(panel).toContainText("127.0.0.1:3128");
  await expect(panel).toContainText("127.0.0.1:29000");
  await expect(panel).toContainText("SOCKS5");
  await expect(panel).not.toContainText("允许未验证的 HTTP 代理");
  await expect(panel.locator(".endpoint-change-notice")).toHaveCount(0);
});

test("stops the running tunnel from the connection details panel", async ({ page }) => {
  await page.getByRole("button", { name: "启动该配置" }).first().click();
  await expect(page.getByRole("button", { name: "停止该配置" })).toBeVisible();

  await page.getByRole("button", { name: "活动连接" }).click();
  await page
    .locator(".table-row", {
      has: page.locator(".name-cell strong", { hasText: "Office Proxy" }),
    })
    .click();

  const detailsPanel = page.locator(".connection-details-panel");
  await detailsPanel.getByRole("button", { name: "停止连接" }).click();

  await expect(detailsPanel.getByText("连接已停止")).toBeVisible();
  await expect(detailsPanel.getByRole("button", { name: "前往编辑配置" })).toBeVisible();
});

test("opens the profile editor from the connection details panel", async ({ page }) => {
  await page.getByRole("button", { name: "启动该配置" }).first().click();
  await expect(page.getByRole("button", { name: "停止该配置" })).toBeVisible();

  await page.getByRole("button", { name: "活动连接" }).click();
  await page
    .locator(".table-row", {
      has: page.locator(".name-cell strong", { hasText: "Office Proxy" }),
    })
    .click();

  await page
    .locator(".connection-details-panel")
    .getByRole("button", { name: "前往编辑配置" })
    .click();

  await expect(page.locator(".top-tabs button", { hasText: "配置列表" })).toHaveClass(/active/);
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();
  await expect(page.locator(".editor-header h2")).toHaveText("编辑配置");
});

test("preserves an unsaved profile draft after visiting the connection details panel", async ({
  page,
}) => {
  await profileName(page, "Office Proxy").click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();
  await page.getByLabel("配置名称").fill("Office Proxy Dirty");
  await expect(page.locator(".editor-header span")).toHaveText("有未保存修改");

  await page.getByRole("button", { name: "活动连接" }).click();
  await expect(page.locator(".connection-details-panel")).toHaveCount(0);

  await page.locator(".top-tabs").getByRole("button", { name: "配置列表" }).click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();
  await expect(page.getByLabel("配置名称")).toHaveValue("Office Proxy Dirty");
  await expect(page.locator(".editor-header span")).toHaveText("有未保存修改");
});

test("preserves a dirty draft when jumping from connection details back to the editor", async ({
  page,
}) => {
  await page.getByRole("button", { name: "启动该配置" }).first().click();
  await expect(page.getByRole("button", { name: "停止该配置" })).toBeVisible();

  await profileName(page, "Office Proxy").click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();
  await page.getByLabel("配置名称").fill("Office Proxy Dirty");
  await expect(page.locator(".editor-header span")).toHaveText("有未保存修改");

  await page.getByRole("button", { name: "活动连接" }).click();
  await page
    .locator(".table-row", {
      has: page.locator(".name-cell strong", { hasText: "Office Proxy" }),
    })
    .click();

  const detailsPanel = page.locator(".connection-details-panel");
  await expect(detailsPanel).toBeVisible();
  await detailsPanel.getByRole("button", { name: "前往编辑配置" }).click();

  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();
  await expect(page.getByLabel("配置名称")).toHaveValue("Office Proxy Dirty");
  await expect(page.locator(".editor-header span")).toHaveText("有未保存修改");
});

test("opens the log page with the matching profile filter from connection details", async ({
  page,
}) => {
  await page.getByRole("button", { name: "启动该配置" }).first().click();
  await expect(page.getByRole("button", { name: "停止该配置" })).toBeVisible();

  await page.getByRole("button", { name: "活动连接" }).click();
  await page
    .locator(".table-row", {
      has: page.locator(".name-cell strong", { hasText: "Office Proxy" }),
    })
    .click();

  await page
    .locator(".connection-details-panel")
    .getByRole("button", { name: "查看该配置日志" })
    .click();

  await expect(page.locator(".top-tabs button", { hasText: "日志" })).toHaveClass(/active/);
  await expect(page.locator(".log-page").getByLabel("配置过滤")).toHaveValue("profile-office");
});

test("keeps a dirty draft after jumping to logs from the connection details panel", async ({
  page,
}) => {
  await page.getByRole("button", { name: "启动该配置" }).first().click();
  await expect(page.getByRole("button", { name: "停止该配置" })).toBeVisible();

  await profileName(page, "Office Proxy").click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();
  await page.getByLabel("配置名称").fill("Office Proxy Dirty");
  await expect(page.locator(".editor-header span")).toHaveText("有未保存修改");

  await page.getByRole("button", { name: "活动连接" }).click();
  await page
    .locator(".table-row", {
      has: page.locator(".name-cell strong", { hasText: "Office Proxy" }),
    })
    .click();
  await page
    .locator(".connection-details-panel")
    .getByRole("button", { name: "查看该配置日志" })
    .click();

  await expect(page.locator(".top-tabs button", { hasText: "日志" })).toHaveClass(/active/);
  await expect(page.locator(".editor-panel")).toHaveCount(0);

  await page.locator(".top-tabs").getByRole("button", { name: "配置列表" }).click();
  await profileName(page, "Office Proxy").click();
  await expect(page.getByRole("heading", { name: "编辑配置" })).toBeVisible();
  await expect(page.getByLabel("配置名称")).toHaveValue("Office Proxy Dirty");
  await expect(page.locator(".editor-header span")).toHaveText("有未保存修改");
});

test("hides the right panel on the connections page until a tunnel is selected", async ({
  page,
}) => {
  await page.getByRole("button", { name: "活动连接" }).click();
  await expect(page.locator(".connection-details-panel")).toHaveCount(0);
  await expect(page.locator(".editor-panel")).toHaveCount(0);

  await page.locator(".top-tabs").getByRole("button", { name: "配置列表" }).click();
  await page.getByRole("button", { name: "启动该配置" }).first().click();
  await expect(page.getByRole("button", { name: "停止该配置" })).toBeVisible();

  await page.getByRole("button", { name: "活动连接" }).click();
  await expect(page.locator(".connection-details-panel")).toHaveCount(0);
});

test("shows connecting and stopping lifecycle states", async ({ page }) => {
  await page.getByRole("button", { name: "选择 Office Proxy" }).click();

  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.holdStart = true;
  });
  await page.getByRole("button", { name: "启动", exact: true }).click();
  await expect(page.getByText("连接中")).toBeVisible();
  await expect(page.getByText("正在建立 SSH 连接。")).toBeVisible();
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseStart?.());
  await expect(page.getByRole("button", { name: "停止该配置" })).toBeVisible();

  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.holdStop = true;
  });
  await page.getByRole("button", { name: "停止", exact: true }).click();
  await expect(page.getByText("停止中")).toBeVisible();
  await expect(page.getByText("正在停止 SSH 反向隧道。")).toBeVisible();
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseStop?.());
  await expect(page.getByRole("button", { name: "启动该配置" }).first()).toBeVisible();
});

test("cancels a pending start without blocking another profile or accepting a stale reply", async ({ page }) => {
  const office = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
  const home = page.locator(".table-row", { has: profileName(page, "Home Lab") });
  await page.evaluate(() => { window.__SSHNET_TEST_CONTROLS__!.holdStart = true; });
  await office.getByRole("button", { name: "启动该配置" }).click();
  await expect(office.getByRole("button", { name: "取消连接" })).toBeEnabled();
  await page.evaluate(() => { window.__SSHNET_TEST_CONTROLS__!.holdStart = false; });
  await home.getByRole("button", { name: "启动该配置" }).click();
  await expect(home.locator(".status-cell")).toHaveClass(/running/);
  await office.getByRole("button", { name: "取消连接" }).click();
  await expect(office.locator(".status-cell")).toHaveClass(/stopped/);
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseStart?.());
  await expect(office.getByRole("button", { name: "启动该配置" })).toBeEnabled();
  await expect(home.locator(".status-cell")).toHaveClass(/running/);
});

test("can cancel background password authentication", async ({ page }) => {
  await page.evaluate(() => { window.__SSHNET_TEST_CONTROLS__!.startInBackground = true; });
  const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
  await profileName(page, "Office Proxy").click();
  await page.getByRole("button", { name: "高级选项" }).click();
  await page.getByLabel("SSH 认证方式").selectOption("password");
  await row.getByRole("button", { name: "启动该配置" }).click();
  await page.getByLabel("SSH 密码", { exact: true }).fill("one-time-password");
  await page.getByRole("button", { name: "启动隧道" }).click();
  await expect(row.locator(".status-cell")).toHaveClass(/authenticating/);
  await row.getByRole("button", { name: "取消连接" }).click();
  await expect(row.locator(".status-cell")).toHaveClass(/stopped/);
});

test("keeps a newer reconnect event when a background connection poll returns late", async ({ page }) => {
  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await page.getByRole("button", { name: "Profiles", exact: true }).click();
  const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
  const cell = row.locator(".status-cell");
  await page.evaluate(() => { window.__SSHNET_TEST_CONTROLS__!.startInBackground = true; });
  await row.getByRole("button", { name: "Start this profile" }).click();
  await expect(row.getByRole("button", { name: "Cancel connection" })).toBeEnabled();
  await page.evaluate(() => { window.__SSHNET_TEST_CONTROLS__!.holdPoll = true; });
  await page.waitForFunction(() => !!window.__SSHNET_TEST_CONTROLS__?.releasePoll);
  await page.evaluate(() => {
    const controls = window.__SSHNET_TEST_CONTROLS__!;
    const status = {
      status: "reconnecting",
      detail: "Office Proxy 已断开，将在 120 秒后第 4 次重连。",
      pid: null,
    };
    controls.setTunnelStatus?.("profile-office", status);
    controls.emitTauriEvent?.("sshnet-status-changed", { profileId: "profile-office", status });
    controls.releasePoll?.();
  });
  await expect(cell).toHaveAttribute("title", "Office Proxy disconnected. Retry 4 in 120 s.");
  await expect(cell).toContainText("Retry in 120 s");
  await page.evaluate(() => {
    const controls = window.__SSHNET_TEST_CONTROLS__!;
    const status = { status: "running", pid: 82, detail: "running", lastConnectedAt: Date.now() };
    controls.setTunnelStatus?.("profile-office", status);
    controls.emitTauriEvent?.("sshnet-status-changed", { profileId: "profile-office", status });
  });
  await expect(row.getByRole("button", { name: "Stop this profile" })).toBeEnabled();
  await expect(cell).toContainText("pid 82");
});

test("keeps sharing blocked while the proxy is rechecked and lets the user cancel", async ({ page }) => {
  const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
  const cell = row.locator(".status-cell");
  const detail = "本地代理验证未通过，已阻止共享。将在 10 秒后第 2 次重试。";
  await page.evaluate((message) => {
    window.__SSHNET_TEST_CONTROLS__!.remotePortRetry = message;
  }, detail);
  await row.getByRole("button", { name: "启动该配置" }).click();
  await expect(cell).toHaveAttribute("title", detail);
  await expect(cell).toContainText("10 秒后重验代理");
  await expect(page.locator(".table-footer")).toContainText("活动连接：0 个");
  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await page.getByRole("button", { name: "Profiles", exact: true }).click();
  await expect(cell).toHaveAttribute("title", /Sharing was blocked.*Retry 2 in 10 s/);
  await expect(cell).toContainText("Recheck proxy in 10 s");
  await row.getByRole("button", { name: "Cancel reconnect" }).click();
  await expect(cell).toHaveClass(/stopped/);
});

test("shows why the local proxy check failed during the retry countdown", async ({ page }) => {
  const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
  const cell = row.locator(".status-cell");
  const detail = "代理未连到本机校验地址，已阻止共享。请在代理软件中将 127.0.0.1 设为直连。将在 10 秒后第 2 次重试。";
  await page.evaluate((message) => {
    window.__SSHNET_TEST_CONTROLS__!.remotePortRetry = message;
  }, detail);
  await row.getByRole("button", { name: "启动该配置" }).click();
  await expect(cell).toHaveAttribute("title", detail);
  await expect(cell).toContainText("代理未连到本机");
  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await page.getByRole("button", { name: "Profiles", exact: true }).click();
  await expect(cell).toHaveAttribute("title", /Make 127\.0\.0\.1 direct.*Retry 2 in 10 s/);
  await expect(cell).toContainText("127.0.0.1 not reached");
});

for (const [subject, source, label, englishTitle, englishLabel] of [
  ["profile", "已保存的配置", "无法读取配置", /saved profile cannot be read.*Retry 4 in 20 s/, "Profiles unreadable"],
  [
    "password or known_hosts",
    "已保存的密码或 known_hosts",
    "无法读取本地数据",
    /saved password or known_hosts cannot be read.*Retry 4 in 20 s/,
    "Stored data unreadable",
  ],
] as const) {
  test(`explains a retry that waits for the saved ${subject} in both languages`, async ({ page }) => {
    const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
    const cell = row.locator(".status-cell");
    const detail = `暂时无法读取${source}，隧道尚未启动。将在 20 秒后第 4 次重试。`;
    await page.evaluate((message) => {
      window.__SSHNET_TEST_CONTROLS__!.remotePortRetry = message;
    }, detail);
    await row.getByRole("button", { name: "启动该配置" }).click();
    await expect(cell).toHaveAttribute("title", detail);
    await expect(cell).toContainText(label);
    await page.getByRole("button", { name: "设置" }).click();
    await page.getByRole("button", { name: /English/ }).click();
    await page.getByRole("button", { name: "Profiles", exact: true }).click();
    await expect(cell).toHaveAttribute("title", englishTitle);
    await expect(cell).toContainText(englishLabel);
  });
}

test("shows a remote port retry in both languages and lets the user cancel it", async ({ page }) => {
  const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
  const cell = row.locator(".status-cell");
  const detail = "远端端口 27890 暂不可用，将在 10 秒后第 1 次重试。";
  await page.evaluate((message) => {
    window.__SSHNET_TEST_CONTROLS__!.remotePortRetry = message;
  }, detail);
  await row.getByRole("button", { name: "启动该配置" }).click();
  await expect(cell).toContainText("等待远端端口");
  await expect(cell).toHaveAttribute("title", detail);
  await expect(row.getByRole("button", { name: "取消重连" })).toBeEnabled();
  await expect(page.locator(".table-footer")).toContainText("活动连接：0 个");

  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await page.getByRole("button", { name: "Profiles", exact: true }).click();
  await page.evaluate(() => {
    const status = {
      status: "reconnecting",
      detail: "远端端口 27890 暂不可用，将在 60 秒后第 21 次重试。",
      pid: null,
    };
    const controls = window.__SSHNET_TEST_CONTROLS__!;
    controls.setTunnelStatus?.("profile-office", status);
    controls.emitTauriEvent?.("sshnet-status-changed", { profileId: "profile-office", status });
  });
  await expect(cell).toContainText("Waiting for port");
  await expect(cell).toHaveAttribute("title", "Remote port 27890 is unavailable. Retry 21 in 60 s.");
  await row.getByRole("button", { name: "Cancel reconnect" }).click();
  await expect(cell).toHaveClass(/stopped/);
  await expect(row.getByRole("button", { name: "Start this profile" })).toBeEnabled();
});

test("keeps the failure detail if a start acknowledgement arrives after a failure event", async ({ page }) => {
  const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
  await page.evaluate(() => { window.__SSHNET_TEST_CONTROLS__!.holdStart = true; });
  await row.getByRole("button", { name: "启动该配置" }).click();
  await expect(row.getByRole("button", { name: "取消连接" })).toBeEnabled();
  await page.evaluate(() => {
    const controls = window.__SSHNET_TEST_CONTROLS__!;
    const status = {
      status: "failed",
      detail: "SSH 反向隧道建立失败：远端端口可能仍被旧 SSH 会话占用，或服务器限制了转发。请稍后重试，持续失败时请检查端口和 sshd 配置。",
      pid: null,
    };
    controls.setTunnelStatus?.("profile-office", status);
    controls.emitTauriEvent?.("sshnet-status-changed", { profileId: "profile-office", status });
    controls.releaseStart?.();
  });
  await expect(row.locator(".status-cell")).toHaveClass(/failed/);
  await expect(row.locator(".status-cell")).toHaveAttribute("title", /旧 SSH 会话/);
  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await page.getByRole("button", { name: "Profiles", exact: true }).click();
  await expect(row.locator(".status-cell")).toHaveAttribute("title", /previous SSH session/);
  await expect(row.getByRole("button", { name: "Start this profile" })).toBeEnabled();
});

for (const stage of ["remote port retry", "background start"]) {
  test(`stops a pending ${stage} before deleting its profile`, async ({ page }) => {
    const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
    await page.evaluate((retry) => {
      const controls = window.__SSHNET_TEST_CONTROLS__!;
      if (retry) {
        controls.remotePortRetry = "远端端口 27890 暂不可用，将在 10 秒后第 1 次重试。";
      } else {
        controls.startInBackground = true;
      }
      controls.holdStop = true;
    }, stage === "remote port retry");
    await row.getByRole("button", { name: "启动该配置" }).click();
    await expect(row.getByRole("button", { name: /取消连接|取消重连/ })).toBeEnabled();
    await row.getByRole("button", { name: "选择 Office Proxy" }).click();
    await page.getByRole("button", { name: "删除", exact: true }).click();
    await page.getByRole("button", { name: "删除配置" }).click();
    await expect(row.locator(".status-cell")).toHaveClass(/stopping/);
    await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseStop?.());
    await expect(row).toBeHidden();
    await expect(profileName(page, "Home Lab")).toBeVisible();
  });
}

test("lets terminal poll status replace a transient hold", async ({ page }) => {
  const officeRow = page.locator(".table-row", {
    has: page.locator(".name-cell strong", { hasText: "Office Proxy" }),
  });

  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.holdStart = true;
  });
  await officeRow.locator(".row-play").click();
  await expect(officeRow.locator(".status-cell")).toHaveClass(/connecting/);

  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.setTunnelStatus?.("profile-office", {
      status: "running",
      detail: "poll tunnel running",
      pid: 4242,
      lastConnectedAt: Date.now(),
    });
  });

  await expect(officeRow.locator(".status-cell")).toHaveClass(/running/, { timeout: 5_000 });
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseStart?.());
});

test("prompts for a one-time password when password auth starts", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  await page.getByRole("button", { name: "高级选项" }).click();
  await page.getByLabel("SSH 认证方式").selectOption("password");

  await page.getByRole("button", { name: "启动该配置" }).first().click();
  const passwordDialog = page.getByRole("dialog", { name: "输入 SSH 密码" });
  await expect(passwordDialog).toBeVisible();
  const passwordInput = passwordDialog.getByLabel("SSH 密码");
  await expect(passwordInput).toBeVisible();

  await passwordInput.fill("correct horse battery staple");
  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.holdStart = true;
  });
  await page.getByRole("button", { name: "启动隧道" }).click();
  await expect(page.getByText("认证中")).toBeVisible();
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseStart?.());

  await expect(page.getByRole("button", { name: "停止该配置" })).toBeVisible();
});

test("can save a password and reuse it on the next start", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  await page.getByRole("button", { name: "高级选项" }).click();
  await page.getByLabel("SSH 认证方式").selectOption("password");
  await page.getByRole("switch", { name: /保存 SSH 密码/ }).click();

  await page.getByRole("button", { name: "启动该配置" }).first().click();
  const passwordDialog = page.getByRole("dialog", { name: "输入 SSH 密码" });
  await expect(passwordDialog).toBeVisible();
  await passwordDialog.getByLabel("SSH 密码").fill("stored-password");
  await page.getByRole("button", { name: "启动隧道" }).click();
  await expect(page.getByRole("button", { name: "停止该配置" })).toBeVisible();

  await page.getByRole("button", { name: "停止该配置" }).click();
  await expect(page.getByRole("button", { name: "启动该配置" }).first()).toBeVisible();

  await page.getByRole("button", { name: "启动该配置" }).first().click();
  await expect(passwordDialog).toBeHidden();
  await expect(page.getByRole("button", { name: "停止该配置" })).toBeVisible();
});

test("asks for the password again after the server of a remembered password changed", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  await page.getByRole("button", { name: "高级选项" }).click();
  await page.getByLabel("SSH 认证方式").selectOption("password");
  await page.getByRole("switch", { name: /保存 SSH 密码/ }).click();
  const row = page.locator(".table-row", { has: profileName(page, "Office Proxy") });
  const start = row.getByRole("button", { name: "启动该配置" });
  const stop = row.getByRole("button", { name: "停止该配置" });
  const passwordDialog = page.getByRole("dialog", { name: "输入 SSH 密码" });

  await start.click();
  await passwordDialog.getByLabel("SSH 密码").fill("stored-password");
  await page.getByRole("button", { name: "启动隧道" }).click();
  await stop.click();
  // The unchanged server starts without a prompt.
  await start.click();
  await stop.click();
  await expect(start).toBeVisible();

  await page.getByRole("button", { name: "常规" }).click();
  await page.getByLabel("服务器 Host").fill("other.example.com");
  await start.click();
  await expect(passwordDialog).toBeVisible();
  await expect(passwordDialog).toContainText("appuser@other.example.com");
  await passwordDialog.getByLabel("SSH 密码").fill("other-password");
  await page.getByRole("button", { name: "启动隧道" }).click();
  await expect(stop).toBeVisible();
});

const editorState = (page: Page) => page.locator(".editor-header span");

const savedNames = (page: Page) =>
  page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.map((item) => item.name));

const saveCount = (page: Page) =>
  page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.saveProfilesCount ?? 0);

async function deleteOnly(page: Page, name: string) {
  const checked = page.locator(".table-body .check-cell.checked");
  while (await checked.count()) {
    await checked.first().click();
  }
  await page.getByRole("button", { name: `选择 ${name}`, exact: true }).click();
  await page.getByRole("button", { name: "删除", exact: true }).click();
  await page.getByRole("button", { name: "删除配置" }).click();
}

test("keeps unsaved edits while another profile is deleted", async ({ page }) => {
  await profileName(page, "Home Lab").click();
  await page.getByLabel("配置名称").fill("Home Draft");
  await deleteOnly(page, "Office Proxy");

  await expect(profileName(page, "Office Proxy")).toHaveCount(0);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByLabel("配置名称")).toHaveValue("Home Draft");
  await expect(editorState(page)).toHaveText("有未保存修改");
  await expect(page.locator(".table-row.focused")).toContainText("Home Lab");
  expect(await savedNames(page)).toEqual(["Home Lab"]);

  await page.getByRole("button", { name: "保存", exact: true }).click();
  await expect(editorState(page)).toHaveText("配置已同步");
  expect(await savedNames(page)).toEqual(["Home Draft"]);
});

test("keeps the open editor on its profile while another profile is deleted", async ({ page }) => {
  await page.getByRole("button", { name: "选择 Home Lab" }).click();
  await page.getByRole("button", { name: "复制", exact: true }).click();
  await page.getByLabel("配置名称").fill("Third");
  await page.getByRole("button", { name: "保存", exact: true }).click();
  await expect(editorState(page)).toHaveText("配置已同步");

  await deleteOnly(page, "Office Proxy");
  await expect(page.locator(".table-row")).toHaveCount(2);
  await expect(page.getByLabel("配置名称")).toHaveValue("Third");
  await expect(page.locator(".table-row.focused")).toContainText("Third");
});

test("keeps edits that were saved while a deleted tunnel was still stopping", async ({ page }) => {
  await page.evaluate(() => {
    const controls = window.__SSHNET_TEST_CONTROLS__!;
    controls.startInBackground = true;
    controls.holdStop = true;
  });
  const home = page.locator(".table-row", { has: profileName(page, "Home Lab") });
  await home.getByRole("button", { name: "启动该配置" }).click();
  await expect(home.getByRole("button", { name: "取消连接" })).toBeEnabled();
  await deleteOnly(page, "Home Lab");
  await expect(home.locator(".status-cell")).toHaveClass(/stopping/);

  await profileName(page, "Office Proxy").click();
  await page.getByLabel("配置名称").fill("Office Saved");
  await page.getByRole("button", { name: "保存", exact: true }).click();
  await expect(editorState(page)).toHaveText("配置已同步");
  await page.getByLabel("配置名称").fill("Office Draft");
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseStop?.());

  await expect(home).toHaveCount(0);
  expect(await savedNames(page)).toEqual(["Office Saved"]);
  await expect(page.getByLabel("配置名称")).toHaveValue("Office Draft");
  await expect(editorState(page)).toHaveText("有未保存修改");
});

test("does not write old settings back when a save and a deletion overlap", async ({ page }) => {
  await page.evaluate(() => {
    const controls = window.__SSHNET_TEST_CONTROLS__!;
    controls.startInBackground = true;
    controls.holdStop = true;
    controls.holdSave = true;
  });
  const home = page.locator(".table-row", { has: profileName(page, "Home Lab") });
  await home.getByRole("button", { name: "启动该配置" }).click();
  await expect(home.getByRole("button", { name: "取消连接" })).toBeEnabled();
  await deleteOnly(page, "Home Lab");
  await profileName(page, "Office Proxy").click();
  await page.getByLabel("配置名称").fill("Office Saved");
  await page.getByRole("button", { name: "保存", exact: true }).click();
  // The backend finishes the stop first. The save waits for the same lock.
  await page.waitForFunction(() => window.__SSHNET_TEST_CONTROLS__!.releaseSave);
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseStop!());
  await expect(home.locator(".status-cell")).not.toHaveClass(/stopping/);
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseSave!());

  await expect(home).toHaveCount(0);
  expect(await savedNames(page)).toEqual(["Office Saved"]);
  await expect(profileName(page, "Office Saved")).toBeVisible();
  await expect(editorState(page)).toHaveText("配置已同步");
});

test("deletes a new profile whose first save has not finished", async ({ page }) => {
  const rows = page.locator(".table-body .table-row");
  await page.locator(".primary-actions .accent-button").click();
  await page.evaluate(() => { window.__SSHNET_TEST_CONTROLS__!.holdSave = true; });
  await page.getByRole("button", { name: "保存", exact: true }).click();
  await page.waitForFunction(() => window.__SSHNET_TEST_CONTROLS__!.releaseSave);
  await deleteOnly(page, "新建配置 3");
  await page.getByRole("dialog", { name: /未保存/ }).locator(".danger-button").click();
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseSave!());
  await expect(rows).toHaveCount(2);
  await expect.poll(() => savedNames(page)).toEqual(["Office Proxy", "Home Lab"]);
  await expect(rows).toHaveCount(2);
});

test("keeps the row of a new profile while another write finishes", async ({ page }) => {
  await page.evaluate(() => { window.__SSHNET_TEST_CONTROLS__!.holdSave = true; });
  await page.locator(".table-row").first().getByRole("button", { name: "下移", exact: true }).click();
  await page.waitForFunction(() => window.__SSHNET_TEST_CONTROLS__!.releaseSave);
  await page.getByRole("button", { name: "新建配置" }).first().click();
  await expect(page.locator(".table-body .table-row")).toHaveCount(3);
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseSave!());
  await expect.poll(() => savedNames(page)).toEqual(["Home Lab", "Office Proxy"]);
  await expect(page.locator(".table-body .table-row")).toHaveCount(3);
});

test("keeps edits that were typed while the profile was being saved", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  await page.getByLabel("配置名称").fill("Office Saved");
  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.holdSave = true;
  });
  await page.getByRole("button", { name: "保存", exact: true }).click();
  await expect(page.getByRole("button", { name: "保存中", exact: true })).toBeDisabled();
  await page.getByLabel("配置名称").fill("Office Draft");
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseSave?.());

  await expect(profileName(page, "Office Saved")).toBeVisible();
  await expect(page.getByLabel("配置名称")).toHaveValue("Office Draft");
  await expect(editorState(page)).toHaveText("有未保存修改");
});

test("removes a new or copied profile from the list when its draft is discarded", async ({ page }) => {
  const rows = page.locator(".table-row");
  const create = page.locator(".primary-actions .accent-button");
  const copy = page.getByRole("button", { name: "复制", exact: true });
  const discardDialog = page.getByRole("dialog", { name: /未保存/ });
  const discard = discardDialog.locator(".danger-button");

  // Closing the editor keeps the draft. It is not a discard.
  await create.click();
  await page.getByLabel("配置名称").fill("Kept Draft");
  await page.getByRole("button", { name: "关闭编辑面板" }).click();
  await expect(rows).toHaveCount(3);
  await profileName(page, "新建配置 3").click();
  await expect(page.getByLabel("配置名称")).toHaveValue("Kept Draft");

  await profileName(page, "Office Proxy").click();
  await discardDialog.getByRole("button").first().click();
  await expect(rows).toHaveCount(3);
  await expect(page.getByLabel("配置名称")).toHaveValue("Kept Draft");

  await profileName(page, "Office Proxy").click();
  await discard.click();
  await expect(rows).toHaveCount(2);
  await expect(page.getByLabel("配置名称")).toHaveValue("Office Proxy");
  await expect(page.getByText("已选择：0 个")).toBeVisible();

  // Creating again replaces the abandoned profile and reuses its number and port.
  await create.click();
  const port = await page.getByLabel("远端端口").inputValue();
  await create.click();
  await discard.click();
  await expect(rows).toHaveCount(3);
  await expect(profileName(page, "新建配置 3")).toHaveCount(1);
  await expect(page.getByLabel("远端端口")).toHaveValue(port);
  await expect(page.getByText("已选择：1 个")).toBeVisible();

  // Copying a saved profile drops the abandoned one, and the copy can be abandoned too.
  await page.getByRole("button", { name: "选择 新建配置 3" }).click();
  await page.getByRole("button", { name: "选择 Home Lab" }).click();
  await copy.click();
  await discard.click();
  await expect(rows).toHaveCount(3);
  await expect(profileName(page, "新建配置 3")).toHaveCount(0);
  await expect(rows.last()).toContainText("Home Lab");
  await profileName(page, "Office Proxy").click();
  await discard.click();
  await expect(rows).toHaveCount(2);

  // A stored profile stays in the list when only its edits are discarded.
  await page.getByLabel("配置名称").fill("Office Draft");
  await profileName(page, "Home Lab").click();
  await discard.click();
  await expect(rows).toHaveCount(2);
  expect(await saveCount(page)).toBe(0);

  await page.getByLabel("配置名称").fill("Home Saved");
  await page.getByRole("button", { name: "保存", exact: true }).click();
  await expect(editorState(page)).toHaveText("配置已同步");
  expect(await savedNames(page)).toEqual(["Office Proxy", "Home Saved"]);
});

test("never writes an unsaved new profile when others are deleted or reordered", async ({ page }) => {
  await page.locator(".primary-actions .accent-button").click();
  await page.getByLabel("配置名称").fill("Brand New");
  await expect(page.locator(".reorder-step:enabled")).toHaveCount(0);

  await deleteOnly(page, "Home Lab");
  await expect(page.locator(".table-row")).toHaveCount(2);
  expect(await savedNames(page)).toEqual(["Office Proxy"]);
  await expect(page.getByLabel("配置名称")).toHaveValue("Brand New");
  await expect(editorState(page)).toHaveText("有未保存修改");

  await page.getByRole("button", { name: "保存", exact: true }).click();
  await expect(editorState(page)).toHaveText("配置已同步");
  expect(await savedNames(page)).toEqual(["Office Proxy", "Brand New"]);

  // Deleting a profile that was never saved has nothing to write.
  const saves = await saveCount(page);
  await page.locator(".primary-actions .accent-button").click();
  await page.getByRole("button", { name: "删除", exact: true }).click();
  await page.getByRole("button", { name: "删除配置" }).click();
  await page.getByRole("dialog").locator(".danger-button").click();
  await expect(page.locator(".table-row")).toHaveCount(2);
  await expect(page.locator(".editor-panel")).toHaveCount(0);
  expect(await saveCount(page)).toBe(saves);
});

const saveFailure = "保存文件失败 C:\\Users\\someuser\\AppData\\Roaming\\com.sshnet.share\\profiles.json：os error 5";

async function setSaveError(page: Page, message: string | undefined) {
  await page.evaluate((value) => {
    window.__SSHNET_TEST_CONTROLS__!.saveProfilesError = value;
  }, message);
}

test("explains a new order that could not be saved while the runtime log is hidden", async ({ page }) => {
  await page.getByRole("button", { name: "隐藏", exact: true }).click();
  await setSaveError(page, saveFailure);
  const rowNames = page.locator(".table-body .name-cell strong");
  await page.locator(".table-row").first().getByRole("button", { name: "下移", exact: true }).click();
  await page.locator(".window-tool-item").first().getByRole("button").click();
  const panel = page.locator(".notifications-panel");
  await expect(panel).toContainText("新顺序未保存");
  await expect(panel).toContainText(saveFailure);
  await expect(rowNames.first()).toHaveText("Office Proxy");
});

test("shows a failed save in the editor while the runtime log is hidden", async ({ page }) => {
  await page.getByRole("button", { name: "隐藏", exact: true }).click();
  await setSaveError(page, saveFailure);
  await profileName(page, "Office Proxy").click();
  await page.getByLabel("配置名称").fill("Office Draft");
  const save = page.getByRole("button", { name: "保存", exact: true });
  const error = page.locator(".editor-panel").getByRole("alert");

  await save.click();
  await expect(error).toContainText(saveFailure);
  // The long path must wrap instead of widening the panel.
  expect(await page.locator(".editor-panel").evaluate((panel) => panel.scrollWidth - panel.clientWidth)).toBe(0);
  await expect(page.getByLabel("配置名称")).toHaveValue("Office Draft");
  await expect(editorState(page)).toHaveText("有未保存修改");
  await page.getByLabel("配置名称").fill("Office Draft 2");
  await expect(error).toHaveCount(0);

  // Starting saves first. The reason must also show when the editor was closed.
  await page.getByRole("button", { name: "关闭编辑面板" }).click();
  await page.locator(".table-row", { has: profileName(page, "Office Proxy") })
    .getByRole("button", { name: "启动该配置" }).click();
  await expect(error).toContainText(saveFailure);

  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await page.getByRole("button", { name: "Profiles", exact: true }).click();
  await profileName(page, "Office Proxy").click();
  await expect(error).toHaveText(
    "Failed to save profiles: Could not save the file C:\\Users\\someuser\\AppData\\Roaming\\com.sshnet.share\\profiles.json: os error 5",
  );

  await setSaveError(page, undefined);
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(editorState(page)).toHaveText("Profile synced");
  await expect(error).toHaveCount(0);
  expect(await savedNames(page)).toEqual(["Office Draft 2", "Home Lab"]);
});

test("does not carry a failed save over to another profile", async ({ page }) => {
  await setSaveError(page, saveFailure);
  await page.locator(".primary-actions .accent-button").click();
  await page.getByRole("button", { name: "保存", exact: true }).click();
  await expect(page.locator(".editor-panel").getByRole("alert")).toContainText(saveFailure);

  // The profile was not stored, so it is still a draft that can be discarded.
  await profileName(page, "Office Proxy").click();
  await page.getByRole("dialog").locator(".danger-button").click();
  await expect(page.getByLabel("配置名称")).toHaveValue("Office Proxy");
  await expect(page.locator(".editor-panel").getByRole("alert")).toHaveCount(0);
  await expect(page.locator(".table-row")).toHaveCount(2);
});

const discardQuestion = (page: Page) => page.getByRole("dialog", { name: /未保存/ });

// Saves the open editor. The request stays pending until releaseSave runs.
async function saveAndHold(page: Page) {
  await page.evaluate(() => { window.__SSHNET_TEST_CONTROLS__!.holdSave = true; });
  await page.getByRole("button", { name: "保存", exact: true }).click();
  await page.waitForFunction(() => window.__SSHNET_TEST_CONTROLS__!.releaseSave);
}

const releaseSave = (page: Page) =>
  page.evaluate(() => window.__SSHNET_TEST_CONTROLS__!.releaseSave!());

const savedPorts = (page: Page) =>
  page.evaluate(() =>
    window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.map((item) => [item.name, item.remoteProxyPort]));

test("shows the saved settings after leaving and reopening a profile during its save", async ({ page }) => {
  const port = page.getByLabel("远端端口");
  await profileName(page, "Office Proxy").click();
  await port.fill("28001");
  await saveAndHold(page);
  // The last click decides which profile is open after the save.
  await profileName(page, "Home Lab").click();
  await profileName(page, "Office Proxy").click();
  await releaseSave(page);
  await expect(editorState(page)).toHaveText("配置已同步");
  await expect(discardQuestion(page)).toHaveCount(0);
  await expect(page.getByLabel("配置名称")).toHaveValue("Office Proxy");
  await expect(port).toHaveValue("28001");

  // Neither a start nor the next save may use the replaced port.
  await page.locator(".table-row", { has: profileName(page, "Office Proxy") })
    .getByRole("button", { name: "启动该配置" }).click();
  await expect
    .poll(() => page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.lastStartedProfile?.remoteProxyPort))
    .toBe(28001);
  await page.getByLabel("配置名称").fill("Office Renamed");
  await page.getByRole("button", { name: "保存", exact: true }).click();
  await expect(editorState(page)).toHaveText("配置已同步");
  expect(await savedPorts(page)).toEqual([["Office Renamed", 28001], ["Home Lab", 27901]]);
});

test("opens another profile without a question once a pending save has finished", async ({ page }) => {
  const rows = page.locator(".table-body .table-row");
  const name = page.getByLabel("配置名称");
  const port = page.getByLabel("远端端口");
  await profileName(page, "Office Proxy").click();
  await port.fill("28001");
  await saveAndHold(page);
  await profileName(page, "Home Lab").click();
  await releaseSave(page);
  await expect(name).toHaveValue("Home Lab");
  await expect(discardQuestion(page)).toHaveCount(0);
  await profileName(page, "Office Proxy").click();
  await expect(port).toHaveValue("28001");
  await expect(editorState(page)).toHaveText("配置已同步");

  // The first save of a new profile cannot be discarded any more.
  await page.locator(".primary-actions .accent-button").click();
  await saveAndHold(page);
  await profileName(page, "Home Lab").click();
  await releaseSave(page);
  await expect(name).toHaveValue("Home Lab");
  await expect(discardQuestion(page)).toHaveCount(0);
  await expect(rows).toHaveCount(3);
  await expect(profileName(page, "新建配置 3")).toHaveCount(1);
  expect(await savedNames(page)).toEqual(["Office Proxy", "Home Lab", "新建配置 3"]);
});

test("copies and creates profiles from the list as it is after a pending save", async ({ page }) => {
  const name = page.getByLabel("配置名称");
  const port = page.getByLabel("远端端口");
  await profileName(page, "Office Proxy").click();
  await page.getByRole("button", { name: "选择 Office Proxy", exact: true }).click();
  await port.fill("28001");
  await saveAndHold(page);
  await page.getByRole("button", { name: "复制", exact: true }).click();
  await releaseSave(page);
  await expect(name).toHaveValue("Office Proxy 副本");
  await expect(port).toHaveValue("28002");
  await expect(discardQuestion(page)).toHaveCount(0);

  await saveAndHold(page);
  await page.locator(".primary-actions .accent-button").click();
  await releaseSave(page);
  await expect(name).toHaveValue("新建配置 4");
  await expect(discardQuestion(page)).toHaveCount(0);
  await expect(page.locator(".table-body .table-row")).toHaveCount(4);
  expect(await savedPorts(page)).toEqual([
    ["Office Proxy", 28001], ["Home Lab", 27901], ["Office Proxy 副本", 28002],
  ]);
});

test("asks about edits typed during a pending save only when the profile is left", async ({ page }) => {
  const name = page.getByLabel("配置名称");
  await profileName(page, "Office Proxy").click();
  await name.fill("Office Saved");
  await saveAndHold(page);
  await profileName(page, "Home Lab").click();
  await profileName(page, "Office Proxy").click();
  await name.fill("Office Draft");
  await releaseSave(page);
  await expect(profileName(page, "Office Saved")).toBeVisible();
  await expect(discardQuestion(page)).toHaveCount(0);
  await expect(name).toHaveValue("Office Draft");
  await expect(editorState(page)).toHaveText("有未保存修改");

  await saveAndHold(page);
  await name.fill("Office Draft 2");
  await profileName(page, "Home Lab").click();
  await expect(discardQuestion(page)).toHaveCount(0);
  await releaseSave(page);
  await expect(discardQuestion(page)).toBeVisible();
  await discardQuestion(page).getByRole("button").first().click();
  await expect(name).toHaveValue("Office Draft 2");
  await expect(editorState(page)).toHaveText("有未保存修改");
  expect(await savedNames(page)).toEqual(["Office Draft", "Home Lab"]);
});

test("keeps the editor closed if it was closed or left during a pending save", async ({ page }) => {
  const editor = page.locator(".editor-panel");
  const settings = page.locator(".settings-page");
  // The save has finished, and a waiting click would have acted by now.
  const saved = async (port: number) => {
    await expect.poll(() => savedPorts(page)).toEqual([["Office Proxy", port], ["Home Lab", 27901]]);
    await page.evaluate(() => new Promise((done) => setTimeout(done, 200)));
  };
  await profileName(page, "Office Proxy").click();
  await page.getByLabel("远端端口").fill("28001");
  await saveAndHold(page);
  await profileName(page, "Home Lab").click();
  await editor.locator(".editor-header button").click();
  await expect(editor).toHaveCount(0);
  await releaseSave(page);
  await saved(28001);
  await expect(editor).toHaveCount(0);
  await profileName(page, "Office Proxy").click();
  await expect(page.getByLabel("配置名称")).toHaveValue("Office Proxy");
  await expect(editorState(page)).toHaveText("配置已同步");

  await page.getByLabel("远端端口").fill("28002");
  await saveAndHold(page);
  await page.locator(".primary-actions .accent-button").click();
  await page.getByRole("button", { name: "设置" }).click();
  await expect(settings).toBeVisible();
  await releaseSave(page);
  await saved(28002);
  await expect(settings).toBeVisible();
  await page.getByRole("button", { name: "配置列表", exact: true }).click();
  await expect(page.locator(".table-body .table-row")).toHaveCount(2);
  await expect(editor).toHaveCount(0);
});

test("asks before leaving a profile whose pending save fails", async ({ page }) => {
  const name = page.getByLabel("配置名称");
  const error = page.locator(".editor-panel").getByRole("alert");
  await profileName(page, "Office Proxy").click();
  await name.fill("Office Draft");
  await saveAndHold(page);
  await setSaveError(page, saveFailure);
  await profileName(page, "Home Lab").click();
  await expect(discardQuestion(page)).toHaveCount(0);
  await releaseSave(page);
  await expect(discardQuestion(page)).toBeVisible();
  await expect(error).toContainText(saveFailure);
  await expect(name).toHaveValue("Office Draft");

  await discardQuestion(page).locator(".danger-button").click();
  await expect(name).toHaveValue("Home Lab");
  await expect(error).toHaveCount(0);
  await profileName(page, "Office Proxy").click();
  await expect(name).toHaveValue("Office Proxy");
  expect(await savedNames(page)).toBeUndefined();
});

test("shows why profiles could not be deleted and lets the user retry", async ({ page }) => {
  await page.getByRole("button", { name: "隐藏", exact: true }).click();
  await setSaveError(page, saveFailure);
  await profileName(page, "Office Proxy").click();
  await deleteOnly(page, "Office Proxy");

  const dialog = page.getByRole("dialog", { name: "删除 1 个配置？" });
  await expect(dialog.getByRole("alert")).toContainText(saveFailure);
  await expect(page.locator(".table-row")).toHaveCount(2);
  await expect(page.getByLabel("配置名称")).toHaveValue("Office Proxy");
  await expect(page.getByText("已选择：1 个")).toBeVisible();

  await setSaveError(page, undefined);
  await dialog.getByRole("button", { name: "删除配置" }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.locator(".table-row")).toHaveCount(1);
  expect(await savedNames(page)).toEqual(["Home Lab"]);

  // The next question starts without the old error.
  await deleteOnly(page, "Home Lab");
  await expect(page.locator(".table-row")).toHaveCount(0);
});

test("lets a comma be typed at the end of NO_PROXY", async ({ page }) => {
  await profileName(page, "Office Proxy").click();
  await page.getByRole("button", { name: "高级选项" }).click();
  const field = page.getByLabel("NO_PROXY");
  await field.fill("");
  await field.pressSequentially("localhost, ");
  await expect(field).toHaveValue("localhost, ");
  await field.pressSequentially("*.corp.example,");
  await expect(field).toHaveValue("localhost, *.corp.example,");
  // Another window takes the focus. The field stays the active element.
  await field.evaluate((element) => element.dispatchEvent(new FocusEvent("focusout", { bubbles: true })));
  await expect(field).toHaveValue("localhost, *.corp.example,");
  await field.blur();
  await expect(field).toHaveValue("localhost,*.corp.example");

  await page.getByRole("button", { name: "保存", exact: true }).click();
  await expect(editorState(page)).toHaveText("配置已同步");
  expect(await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.lastSavedProfiles?.[0].noProxy))
    .toEqual(["localhost", "*.corp.example"]);

  await field.pressSequentially(",");
  await profileName(page, "Home Lab").click();
  await page.getByRole("dialog").locator(".danger-button").click();
  await expect(field).toHaveValue("localhost,127.0.0.1,::1");

  await page.getByRole("button", { name: "设置" }).click();
  const defaults = page.getByLabel("默认 NO_PROXY");
  await defaults.fill("");
  await defaults.pressSequentially("localhost,10.0.0.0/8,");
  await expect(defaults).toHaveValue("localhost,10.0.0.0/8,");
  await defaults.blur();
  await expect(defaults).toHaveValue("localhost,10.0.0.0/8");
});

test("shows the result when proxy auto-detection finds nothing or fails", async ({ page }) => {
  await page.getByRole("button", { name: "隐藏", exact: true }).click();
  await profileName(page, "Office Proxy").click();
  const result = page.locator(".proxy-tools + .inline-status");
  const detect = page.getByRole("button", { name: "自动检测代理" });
  const notFound = "未在 9 个候选端口中识别到 HTTP 或 SOCKS5 本地代理。";
  await page.evaluate((detail) => {
    window.__SSHNET_TEST_CONTROLS__!.discoveryDetail = detail;
  }, notFound);
  await detect.click();
  await expect(result).toHaveText(notFound);
  await expect(result).not.toHaveClass(/ready/);
  await expect(editorState(page)).toHaveText("配置已同步");

  await page.evaluate(() => {
    window.__SSHNET_TEST_CONTROLS__!.discoveryError = "test failure";
  });
  await detect.click();
  await expect(result).toContainText("test failure");
});

test("shows backend app events in English", async ({ page }) => {
  await page.getByRole("button", { name: "设置" }).click();
  await page.getByRole("button", { name: /English/ }).click();
  await page.evaluate(() => window.__SSHNET_TEST_CONTROLS__?.emitTauriEvent?.("sshnet-event", {
    id: 124,
    timestampMs: Date.now(),
    level: "WARN",
    category: "tunnel",
    title: "恢复记录未保存",
    message: "隧道已停止，但自动恢复记录暂时无法更新。应用会继续重试；如果在成功前退出，下次启动时可能重新共享。",
    profileId: "profile-office",
  }));
  await page.locator(".window-tool-item").first().getByRole("button").click();
  const panel = page.locator(".notifications-panel");
  await expect(panel).toContainText("Restore record not saved");
  await expect(panel).toContainText("sharing may resume at the next launch");
});
