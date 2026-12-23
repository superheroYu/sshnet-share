import type { ActiveEndpoint, EnvironmentCheck, Profile, ProxyTrustScope, TunnelStatus } from "../types/domain";
import type { LocaleText } from "../i18n/localeText";
import { localeText } from "../i18n/localeText";
import { displayProfileName } from "./display";

export const helperStartupTimeout = { min: 5, max: 180, default: 30 } as const;

export function validHelperStartupTimeout(seconds: number) {
  return Number.isInteger(seconds) && seconds >= helperStartupTimeout.min && seconds <= helperStartupTimeout.max;
}

export function validLocalProxyPort(port: number) {
  return Number.isInteger(port) && port >= 1 && port <= 65535;
}

export const initialChecks: EnvironmentCheck[] = [
  {
    key: "ssh",
    label: "OpenSSH Client",
    status: "pending",
    detail: "正在检测 ssh.exe",
  },
  {
    key: "sshKeyscan",
    label: "ssh-keyscan",
    status: "pending",
    detail: "正在检测 Host Key 扫描工具",
  },
  {
    key: "webview2",
    label: "WebView2 Runtime",
    status: "pending",
    detail: "正在检测桌面 Web 渲染运行时",
  },
  {
    key: "profile",
    label: "Profile Store",
    status: "pending",
    detail: "等待初始化配置存储",
  },
];

export function createProfile(overrides: Partial<Profile> = {}): Profile {
  const id =
    overrides.id ??
    (typeof crypto !== "undefined" && "randomUUID" in crypto
      ? crypto.randomUUID()
      : `profile-${Date.now()}`);

  return {
    id,
    schemaVersion: 1,
    name: localeText["zh-CN"].profile.newBase,
    localProxyHost: "127.0.0.1",
    localProxyPort: 2334,
    localProxyProtocol: "http",
    allowUnverifiedProxy: false,
    unverifiedProxyScope: null,
    tunnelMode: "standard",
    sshHost: "example.com",
    sshPort: 22,
    sshUser: "appuser",
    authMethod: "key",
    privateKeyPath: "",
    connectTimeoutSeconds: 10,
    helperStartupTimeoutSeconds: helperStartupTimeout.default,
    flowControl: "stable",
    reconnectEnabled: false,
    reconnectIntervalSeconds: 10,
    rememberSshPassword: false,
    lastConnectedAt: null,
    remoteBindHost: "127.0.0.1",
    remoteProxyPort: 27890,
    noProxy: ["localhost", "127.0.0.1", "::1"],
    ...overrides,
  };
}

export const fallbackProfile = createProfile({
  id: "default",
  name: localeText["zh-CN"].profile.defaultName,
});

// Keep the consent scope separate from credentials and unrelated settings.
function proxyScope(profile: Profile): ProxyTrustScope {
  return {
    id: profile.id,
    localProxyHost: profile.localProxyHost,
    localProxyPort: profile.localProxyPort,
    localProxyProtocol: profile.localProxyProtocol,
    sshHost: profile.sshHost,
    sshPort: profile.sshPort,
    sshUser: profile.sshUser,
    remoteBindHost: profile.remoteBindHost,
    remoteProxyPort: profile.remoteProxyPort,
  };
}

export const proxyTrustFields = Object.keys(proxyScope(fallbackProfile)) as (keyof ProxyTrustScope)[];

// Keep runtime endpoints out of the saved profile and editor draft.
export function runningEndpoint(profile: Profile, status?: TunnelStatus): ActiveEndpoint {
  return status?.status === "running" && status.activeEndpoint?.id === profile.id
    ? status.activeEndpoint
    : profile;
}

export function endpointChanged(profile: Profile, endpoint: ActiveEndpoint): boolean {
  return endpoint.allowUnverifiedProxy !== profile.allowUnverifiedProxy
    || proxyTrustFields.some((key) => endpoint[key] !== profile[key]);
}

type StoredProfile = Omit<Profile, "flowControl"> & {
  flowControl?: Profile["flowControl"];
  limitInFlight?: boolean;
};

export function normalizeLoadedProfile({ limitInFlight: _legacy, ...profile }: StoredProfile): Profile {
  // Neither value of the 0.1.5-dev.2 toggle is opt-in consent to the larger window.
  const flow = profile.flowControl;
  const scope = profile.unverifiedProxyScope;
  const trusted = profile.allowUnverifiedProxy === true && profile.localProxyProtocol === "http"
    && !!scope && proxyTrustFields.every((key) => scope[key] === profile[key]);
  return {
    ...profile,
    helperStartupTimeoutSeconds: profile.helperStartupTimeoutSeconds ?? helperStartupTimeout.default,
    flowControl: flow === "throughput" || flow === "weakNetwork" ? flow : "stable",
    allowUnverifiedProxy: trusted,
    unverifiedProxyScope: trusted ? scope : null,
  };
}

// A new connection updates lastConnectedAt. That is not an edit by the user.
export function settingsOf(profile: Profile) {
  return JSON.stringify({ ...profile, lastConnectedAt: null });
}

export function editProfile(current: Profile, changes: Partial<Profile>): Profile {
  const next = { ...current, ...changes };
  if (!next.allowUnverifiedProxy || next.localProxyProtocol !== "http"
      || proxyTrustFields.some((key) => next[key] !== current[key])) {
    next.allowUnverifiedProxy = false;
    next.unverifiedProxyScope = null;
  } else if (changes.allowUnverifiedProxy === true) {
    // Changing an endpoint must never silently renew its authorization.
    next.unverifiedProxyScope = proxyScope(next);
  }
  // An invalid draft must not block saving once the input is hidden.
  if (next.tunnelMode !== "autoRelease" && !validHelperStartupTimeout(next.helperStartupTimeoutSeconds)) {
    next.helperStartupTimeoutSeconds = helperStartupTimeout.default;
  }
  return next;
}

export function firstProfileValidationError(
  profile: Profile,
  profiles: Profile[],
  text: LocaleText,
): string | null {
  const remotePortConflict = profiles.find(
    (item) =>
      item.id !== profile.id &&
      normalizedConflictField(item.sshHost) === normalizedConflictField(profile.sshHost) &&
      item.sshPort === profile.sshPort &&
      normalizedConflictField(item.remoteBindHost) === normalizedConflictField(profile.remoteBindHost) &&
      item.remoteProxyPort === profile.remoteProxyPort,
  );

  if (!profile.name.trim()) {
    return text.messages.validation.nameRequired;
  }
  if (!profile.sshHost.trim()) {
    return text.messages.validation.hostRequired;
  }
  if (!profile.sshUser.trim()) {
    return text.messages.validation.userRequired;
  }
  if (!validLocalProxyPort(profile.localProxyPort)) {
    return text.messages.validation.localPortRange;
  }
  if (profile.sshPort < 1 || profile.sshPort > 65535) {
    return text.messages.validation.sshPortRange;
  }
  if (profile.remoteProxyPort < 1024 || profile.remoteProxyPort > 65535) {
    return text.messages.validation.remotePortRange;
  }
  if (profile.connectTimeoutSeconds < 3 || profile.connectTimeoutSeconds > 60) {
    return text.messages.validation.timeoutRange;
  }
  if (profile.tunnelMode === "autoRelease" && !validHelperStartupTimeout(profile.helperStartupTimeoutSeconds)) {
    return text.messages.validation.helperStartupTimeoutRange;
  }
  if (profile.reconnectIntervalSeconds < 3 || profile.reconnectIntervalSeconds > 3600) {
    return text.messages.validation.reconnectIntervalRange;
  }
  if (remotePortConflict) {
    return text.messages.validation.remotePortConflict(
      displayProfileName(remotePortConflict.name, text),
    );
  }
  return null;
}

export function normalizedConflictField(value: string) {
  return value.trim().toLocaleLowerCase("en-US");
}
