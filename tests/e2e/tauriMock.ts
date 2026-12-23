import { readFileSync } from "node:fs";
import type { Page } from "@playwright/test";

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
    // Takes the place of ~/.ssh/config, so that a test can change it and hold its reads.
    __SSHNET_SSH_CONFIG__?: { read: () => Promise<unknown> };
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

export function profile(overrides: Partial<Profile>): Profile {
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

export const packageVersion: string = JSON.parse(readFileSync("package.json", "utf8")).version;

// Exercise an upgrade from the candidate to the matching stable version.
const [major, minor, patch] = packageVersion.split("-")[0].split(".");
export const updateVersion = packageVersion.includes("-")
  ? [major, minor, patch].join(".")
  : [major, minor, Number(patch) + 1].join(".");

export async function installTauriMock(page: Page) {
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
            if (window.__SSHNET_SSH_CONFIG__) {
              return window.__SSHNET_SSH_CONFIG__.read();
            }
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

export function profileName(page: Page, name: string) {
  return page.locator(".name-cell strong", { hasText: name });
}
