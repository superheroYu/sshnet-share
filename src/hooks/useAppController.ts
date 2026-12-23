import { ChangeEvent, type SetStateAction, useEffect, useMemo, useRef, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { emit, listen } from "@tauri-apps/api/event";
import {
  disable as disableAutostart,
  enable as enableAutostart,
  isEnabled as isAutostartEnabled,
} from "@tauri-apps/plugin-autostart";
import type {
  AppSettings,
  DefaultProfileSettings,
  EditorTab,
  EnvironmentCheck,
  LocalProxyCandidate,
  LocalProxyDiscoveryResult,
  Profile,
  ProxyProbeResult,
  ResolvedColorMode,
  RuntimeLogMode,
  SectionKey,
  StartupPreferences,
  TunnelStatus,
} from "../types/domain";
import { isStoppableTunnelStatus } from "../types/domain";
import { localeText } from "../i18n/localeText";
import {
  APP_SETTINGS_STORAGE_KEY,
  type DefaultNumberSettingKey,
  clampDefaultNumberSetting,
  defaultProfileOverrides,
  loadAppSettings,
  resolveColorMode,
} from "../lib/appSettings";
import {
  createProfile,
  editProfile,
  fallbackProfile,
  firstProfileValidationError,
  initialChecks,
  normalizeLoadedProfile,
  proxyTrustFields,
  runningEndpoint,
  settingsOf,
} from "../lib/profile";
import { buildServerCommand, buildSshPreview } from "../lib/sshPreview";
import {
  displayBackendDetail,
  displayError,
  displayProfileName,
  unverifiedProxyDetail,
} from "../lib/display";
import { useAppLogs } from "./useAppLogs";
import { useAppEvents } from "./useAppEvents";
import { useDiagnosticBundle } from "./useDiagnosticBundle";
import { useAppUpdates } from "./useAppUpdates";
import { useKnownHostsController } from "./useKnownHostsController";
import { useSshConfigHosts } from "./useSshConfigHosts";
import { useSshPasswordPrompt } from "./useSshPasswordPrompt";
import { useTunnelStatuses } from "./useTunnelStatuses";

// The ref already holds the new value when code continues after an await. The state
// follows with the next render.
function useLatestState<T>(initial: T) {
  const [value, setValue] = useState<T>(initial);
  const latest = useRef(value);
  const setLatest = (next: SetStateAction<T>) => {
    latest.current =
      typeof next === "function" ? (next as (current: T) => T)(latest.current) : next;
    setValue(latest.current);
  };
  return [value, setLatest, latest] as const;
}

export function useAppController() {
  const [activeSection, setActiveSection] = useState<SectionKey>("profiles");
  const [appSettings, setAppSettings] = useState<AppSettings>(() => loadAppSettings());
  const [resolvedColorMode, setResolvedColorMode] = useState<ResolvedColorMode>(() =>
    resolveColorMode(appSettings.colorMode),
  );
  const [, setChecks] = useState<EnvironmentCheck[]>(initialChecks);
  const [profiles, setProfiles, latestProfiles] = useLatestState<Profile[]>([]);
  // The list is only known after a successful load. Changing or saving it before
  // then could replace stored profiles with an incomplete list.
  const [profilesLoaded, setProfilesLoaded] = useState(false);
  const [isLoadingProfiles, setIsLoadingProfiles] = useState(true);
  const [loadProfilesError, setLoadProfilesError] = useState<string | null>(null);
  const [selectedProfileId, setSelectedProfileId] = useState("");
  const [selectedConnectionId, setSelectedConnectionId] = useState<string | null>(null);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [draftProfile, setDraftProfile, latestDraft] = useLatestState<Profile>(fallbackProfile);
  const [isDirty, setIsDirty, latestDirty] = useLatestState<boolean>(false);
  const [isSaving, setIsSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [isEditorOpen, setIsEditorOpen] = useState(false);
  const [editorTab, setEditorTab] = useState<EditorTab>("general");
  const [searchQuery, setSearchQuery] = useState("");
  const [proxyProbe, setProxyProbe] = useState<ProxyProbeResult | null>(null);
  const [proxyDiscovery, setProxyDiscovery] = useState<LocalProxyDiscoveryResult | null>(null);
  const proxyRequest = useRef(0);
  const [isBusy, setIsBusy] = useState(false);
  const [isProbingProxy, setIsProbingProxy] = useState(false);
  const [isDiscoveringProxy, setIsDiscoveringProxy] = useState(false);
  const [isStartupSyncing, setIsStartupSyncing] = useState(false);
  const [runtimeLogMode, setRuntimeLogMode] = useState<RuntimeLogMode>("dock");
  const [isFloatingVisible, setIsFloatingVisible] = useState(false);
  const [pendingDiscardChange, setPendingDiscardChange] = useState<{
    resolve: (proceed: boolean) => void;
  } | null>(null);
  const text = localeText[appSettings.language];
  const {
    renderedLogLines,
    runtimeLogLines,
    logLevelFilter,
    logProfileFilter,
    logFromDateTime,
    logToDateTime,
    isExportingLogs,
    isPreviewingLogs,
    lastLogExport,
    logPreview,
    logStorageInfo,
    setLogProfileFilter,
    setLogFromDateTime,
    setLogToDateTime,
    appendLog,
    refreshTunnelLogs,
    clearLogs,
    exportLogs,
    previewLogs,
    setLogPreview,
    openLastLogExportFolder,
    toggleLogLevel,
  } = useAppLogs({ appSettings, text, profiles });
  const { appEvents } = useAppEvents();
  const {
    isExportingDiagnosticBundle,
    lastDiagnosticBundle,
    exportDiagnosticBundle,
    openLastDiagnosticBundleFolder,
  } = useDiagnosticBundle({ text, appendLog });
  const {
    isCheckingForUpdate,
    isInstallingUpdate,
    availableUpdate,
    updateStatusMessage,
    checkForUpdates,
    installAvailableUpdate,
  } = useAppUpdates({ text, appendLog });
  const {
    knownHostsStatus,
    hostKeyScan,
    hostKeyScanMatchesDraft,
    isScanningHostKey,
    isTrustingHostKey,
    pendingHostKeyReplace,
    refreshKnownHostsStatus,
    resetKnownHostsState,
    scanHostKeys,
    trustScannedHostKeys,
    confirmHostKeyReplace,
    cancelHostKeyReplace,
  } = useKnownHostsController({ draftProfile, text, appendLog });
  const {
    passwordPrompt,
    passwordValue,
    setPasswordValue,
    requestSshPassword,
    submitSshPassword,
    cancelSshPassword,
  } = useSshPasswordPrompt();
  const textRef = useRef(text);
  const { tunnelStatuses, refreshTunnelStatuses, beginTunnelCommand } = useTunnelStatuses(
    text,
    (profileId, lastConnectedAt) => {
      const connected = (profile: Profile) =>
        profile.id === profileId ? { ...profile, lastConnectedAt } : profile;
      profilesOnDisk.current = profilesOnDisk.current.map(connected);
      setProfiles((current) => current.map(connected));
      setDraftProfile((current) => current.id === profileId ? { ...current, lastConnectedAt } : current);
    },
  );
  const pendingDiscardResolverRef = useRef<((proceed: boolean) => void) | null>(null);
  // A created or copied profile is listed at once, but only saving it may write it to disk.
  const unsavedNewId = useRef<string | null>(null);
  // The list as it is on disk.
  const profilesOnDisk = useRef<Profile[]>([]);
  const lastWrite = useRef<Promise<unknown>>(Promise.resolve());
  // The running save of the draft.
  const pendingSave = useRef<Promise<unknown> | null>(null);
  // Counts the clicks that open, close or leave the editor. A click that still waits
  // for a save gives way to a later one.
  const leaveRequest = useRef(0);

  useEffect(() => {
    setSaveError(null);
  }, [draftProfile.id]);

  useEffect(() => {
    return () => {
      const resolver = pendingDiscardResolverRef.current;
      pendingDiscardResolverRef.current = null;
      resolver?.(false);
    };
  }, []);

  useEffect(() => {
    textRef.current = text;
  }, [text]);

  useEffect(() => {
    void invoke("set_tray_language", { language: appSettings.language }).catch((error) =>
      appendLog(
        "WARN",
        textRef.current.messages.updateTrayLanguageFailed(displayError(error, textRef.current)),
      ),
    );
  }, [appSettings.language]);

  useEffect(() => {
    let unlisten: (() => void) | undefined;
    let disposed = false;

    void invoke<boolean>("is_floating_window_visible")
      .then((visible) => {
        if (!disposed) {
          setIsFloatingVisible(visible);
        }
      })
      .catch(() => {});

    void listen<boolean>("floating-visibility-changed", ({ payload }) => {
      setIsFloatingVisible(Boolean(payload));
    }).then((handler) => {
      if (disposed) {
        handler();
      } else {
        unlisten = handler;
      }
    });

    return () => {
      disposed = true;
      unlisten?.();
    };
  }, []);

  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }

    window.localStorage.setItem(APP_SETTINGS_STORAGE_KEY, JSON.stringify(appSettings));
    // Mirror language / color mode to the floating overlay window.
    void emit("sshnet-settings-changed", appSettings).catch(() => {});

    const updateResolvedColor = () => {
      setResolvedColorMode(resolveColorMode(appSettings.colorMode));
    };
    updateResolvedColor();

    if (appSettings.colorMode !== "system") {
      return;
    }

    const media = window.matchMedia("(prefers-color-scheme: light)");
    media.addEventListener("change", updateResolvedColor);
    return () => media.removeEventListener("change", updateResolvedColor);
  }, [appSettings]);

  useEffect(() => {
    isAutostartEnabled()
      .then((enabled) => {
        setAppSettings((current) => ({
          ...current,
          startOnBoot: enabled,
        }));
        if (enabled) {
          void enableAutostart().catch((error) =>
            appendLog(
              "WARN",
              textRef.current.messages.updateAutostartFailed(
                displayError(error, textRef.current),
              ),
            ),
          );
        }
      })
      .catch((error) =>
        appendLog(
          "WARN",
          textRef.current.messages.readAutostartFailed(displayError(error, textRef.current)),
        ),
      );
  }, []);

  useEffect(() => {
    invoke<StartupPreferences>("get_startup_preferences")
      .then((preferences) =>
        setAppSettings((current) => ({
          ...current,
          silentStartOnBoot: preferences.silentStartOnBoot,
        })),
      )
      .catch((error) =>
        appendLog(
          "WARN",
          textRef.current.messages.readAutostartFailed(displayError(error, textRef.current)),
        ),
      );
  }, []);

  useEffect(() => {
    invoke<EnvironmentCheck[]>("get_environment_status")
      .then(setChecks)
      .catch((error) => {
        setChecks((current) =>
          current.map((check) =>
            check.key === "ssh"
              ? {
                  ...check,
                  status: "error",
                  detail: textRef.current.messages.envCheckFailed(displayError(error, textRef.current)),
                }
              : check,
          ),
        );
      });

    void loadProfiles();

    void refreshTunnelLogs();
    const timer = window.setInterval(() => void refreshTunnelLogs(), 3000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    const timer = window.setInterval(() => refreshTunnelStatuses(profiles), 3000);
    return () => window.clearInterval(timer);
  }, [profiles]);

  const selectedProfile = useMemo(
    () => profiles.find((profile) => profile.id === selectedProfileId) ?? profiles[0],
    [profiles, selectedProfileId],
  );

  const selectedConnection = useMemo(
    () =>
      selectedConnectionId
        ? profiles.find((profile) => profile.id === selectedConnectionId) ?? null
        : null,
    [profiles, selectedConnectionId],
  );
  const selectedConnectionStatus = selectedConnection
    ? tunnelStatuses[selectedConnection.id]
    : undefined;
  const isSelectedConnectionRunning = selectedConnectionStatus?.status === "running";

  const activeProfiles = useMemo(
    () => profiles.filter((profile) => tunnelStatuses[profile.id]?.status === "running"),
    [profiles, tunnelStatuses],
  );

  const visibleProfiles = useMemo(() => {
    const query = searchQuery.trim().toLowerCase();
    const source = activeSection === "connections" ? activeProfiles : profiles;
    if (!query) {
      return source;
    }
    return source.filter((profile) => {
      const endpoint = activeSection === "connections" ? runningEndpoint(profile, tunnelStatuses[profile.id]) : profile;
      return [profile.name, endpoint.sshHost, endpoint.sshUser, String(endpoint.localProxyPort), String(endpoint.remoteProxyPort)]
        .join(" ")
        .toLowerCase()
        .includes(query);
    });
  }, [activeProfiles, activeSection, profiles, searchQuery, tunnelStatuses]);

  const selectedProfiles = useMemo(
    () => profiles.filter((profile) => selectedIds.includes(profile.id)),
    [profiles, selectedIds],
  );
  const draftValidationError = useMemo(
    () => firstProfileValidationError(draftProfile, profiles, text),
    [draftProfile, profiles, text],
  );
  const visibleProfileIds = useMemo(
    () => new Set(visibleProfiles.map((profile) => profile.id)),
    [visibleProfiles],
  );
  const visibleSelectedProfiles = useMemo(
    () => selectedProfiles.filter((profile) => visibleProfileIds.has(profile.id)),
    [selectedProfiles, visibleProfileIds],
  );
  const invalidSelectedProfileNames = useMemo(
    () =>
      visibleSelectedProfiles
        .filter((profile) =>
          Boolean(
            firstProfileValidationError(
              profile.id === draftProfile.id ? draftProfile : profile,
              profiles,
              text,
            ),
          ),
        )
        .map((profile) => displayProfileName(profile.name, text)),
    [draftProfile, profiles, text, visibleSelectedProfiles],
  );

  const runningCount = profiles.filter(
    (profile) => tunnelStatuses[profile.id]?.status === "running",
  ).length;
  const serverCommand = buildServerCommand(draftProfile);
  const sshPreview = buildSshPreview(draftProfile, tunnelStatuses[draftProfile.id]);
  const isWorkspaceSection = activeSection === "profiles" || activeSection === "connections";
  const showInlineLogs = isWorkspaceSection && runtimeLogMode !== "hidden";
  const canShowEditor =
    isEditorOpen &&
    activeSection === "profiles" &&
    !!selectedProfile &&
    (isDirty || visibleProfileIds.has(selectedProfile.id));
  const { sshConfigHosts, chooseSshConfigHost } = useSshConfigHosts({
    editedProfileId: canShowEditor ? draftProfile.id : null,
    text,
    appendLog,
  });
  const canShowConnectionDetails =
    activeSection === "connections" && selectedConnection !== null;
  const isRightPanelOpen = canShowEditor || canShowConnectionDetails;
  const hasVisibleSelection = visibleSelectedProfiles.length > 0;
  const hasSingleVisibleSelection = visibleSelectedProfiles.length === 1;
  // Reordering rearranges the stored profile array, so it is only allowed when the
  // visible list matches that array 1:1 — i.e. the full Profiles view with no search
  // filter and no unsaved edits in flight.
  const canReorderProfiles =
    profilesLoaded &&
    activeSection === "profiles" &&
    !searchQuery.trim() &&
    !isDirty &&
    !isBusy &&
    !isSaving;

  useEffect(() => {
    if (selectedProfile && selectedProfile.id !== draftProfile.id && !isDirty) {
      setDraftProfile(selectedProfile);
      resetProxyState();
      resetKnownHostsState();
      void refreshKnownHostsStatus(selectedProfile);
    }
  }, [draftProfile.id, isDirty, selectedProfile]);

  async function loadProfiles() {
    setIsLoadingProfiles(true);
    try {
      const storedProfiles = await invoke<Profile[]>("load_profiles");
      const nextProfiles = storedProfiles.map(normalizeLoadedProfile);
      const firstProfile = nextProfiles[0] ?? null;
      unsavedNewId.current = null;
      profilesOnDisk.current = nextProfiles;
      setProfiles(nextProfiles);
      setSelectedProfileId(firstProfile?.id ?? "");
      setSelectedIds([]);
      setDraftProfile(firstProfile ?? fallbackProfile);
      setIsEditorOpen(false);
      setIsDirty(false);
      resetKnownHostsState();
      if (firstProfile) {
        void refreshKnownHostsStatus(firstProfile);
      }
      void refreshTunnelStatuses(nextProfiles);
      setLoadProfilesError(null);
      setProfilesLoaded(true);
    } catch (error) {
      setLoadProfilesError(String(error));
      appendLog(
        "ERROR",
        textRef.current.messages.loadProfilesFailed(displayError(error, textRef.current)),
      );
    } finally {
      setIsLoadingProfiles(false);
    }
  }

  function retryLoadProfiles() {
    // Reloading later would discard the current selection and any unsaved draft.
    if (profilesLoaded || isLoadingProfiles) {
      return;
    }
    void loadProfiles();
  }

  function requestDiscardConfirm(): Promise<boolean> {
    if (!latestDirty.current) {
      return Promise.resolve(true);
    }
    const stale = pendingDiscardResolverRef.current;
    pendingDiscardResolverRef.current = null;
    stale?.(false);
    return new Promise<boolean>((resolve) => {
      pendingDiscardResolverRef.current = resolve;
      setPendingDiscardChange({ resolve });
    });
  }

  function confirmDiscardChange() {
    const resolver = pendingDiscardResolverRef.current;
    pendingDiscardResolverRef.current = null;
    setPendingDiscardChange(null);
    resolver?.(true);
  }

  function cancelDiscardChange() {
    const resolver = pendingDiscardResolverRef.current;
    pendingDiscardResolverRef.current = null;
    setPendingDiscardChange(null);
    resolver?.(false);
  }

  // Asks before leaving unsaved edits. Discarding a profile that was never saved
  // also takes it off the list. Returns false to stay. Callers must read the draft and
  // the list again afterwards, because a save may have finished meanwhile.
  async function leaveDraft() {
    const request = ++leaveRequest.current;
    do {
      // Only the result of a running save tells whether there are unsaved edits.
      while (pendingSave.current) {
        await pendingSave.current;
      }
      if (request !== leaveRequest.current || !(await requestDiscardConfirm())) {
        return false;
      }
      // The keyboard can still reach the save button behind the question.
    } while (pendingSave.current);
    const discardedId = unsavedNewId.current;
    if (discardedId) {
      unsavedNewId.current = null;
      setProfiles((current) => current.filter((profile) => profile.id !== discardedId));
      setSelectedIds((current) => current.filter((id) => id !== discardedId));
    }
    return true;
  }

  // The clicked row may show settings that were replaced while the click waited.
  function listedProfile(clicked: Profile) {
    return latestProfiles.current.find((profile) => profile.id === clicked.id) ?? clicked;
  }

  async function selectProfile(clicked: Profile) {
    const isSameDraft = clicked.id === latestDraft.current.id;
    if (!isSameDraft) {
      if (!(await leaveDraft())) {
        return;
      }
      const profile = listedProfile(clicked);
      setSelectedProfileId(profile.id);
      setDraftProfile(profile);
      setIsDirty(false);
      resetProxyState();
      resetKnownHostsState();
      void refreshKnownHostsStatus(profile);
    } else {
      leaveRequest.current += 1;
      setSelectedProfileId(clicked.id);
    }
    setIsEditorOpen(true);
  }

  function selectConnection(profile: Profile) {
    setSelectedConnectionId(profile.id);
  }

  function clearSelectedConnection() {
    setSelectedConnectionId(null);
  }

  async function openProfileEditor(clicked: Profile) {
    const isSameDraft = clicked.id === latestDraft.current.id;
    if (!isSameDraft) {
      if (!(await leaveDraft())) {
        return;
      }
      const profile = listedProfile(clicked);
      setSelectedProfileId(profile.id);
      setDraftProfile(profile);
      setIsDirty(false);
      resetProxyState();
      resetKnownHostsState();
      void refreshKnownHostsStatus(profile);
    } else {
      leaveRequest.current += 1;
      setSelectedProfileId(clicked.id);
    }
    setIsEditorOpen(true);
    setSearchQuery("");
    setActiveSection("profiles");
  }

  function toggleSelected(id: string) {
    const isSelected = selectedIds.includes(id);
    if (isSelected) {
      setSelectedIds((current) => current.filter((item) => item !== id));
      return;
    }

    setSelectedIds((current) => [...current, id]);
  }

  function toggleSelectAll() {
    const visibleIds = visibleProfiles.map((profile) => profile.id);
    if (!visibleIds.length) {
      setSelectedIds([]);
      return;
    }
    const allVisibleSelected = visibleIds.every((id) => selectedIds.includes(id));
    setSelectedIds(allVisibleSelected ? [] : visibleIds);
  }

  function editSelectedProfile() {
    if (!hasSingleVisibleSelection) {
      return;
    }
    void selectProfile(visibleSelectedProfiles[0]);
  }

  function updateDraft<K extends keyof Profile>(key: K, value: Profile[K]) {
    setDraftProfile((current) => editProfile(current, { [key]: value }));
    setIsDirty(true);
    setSaveError(null);
    if (key === "allowUnverifiedProxy" || proxyTrustFields.some((field) => field === key)) {
      resetProxyState();
    }
    if (key === "sshHost" || key === "sshPort") {
      resetKnownHostsState();
    }
  }

  function updateNumberField(
    key:
      | "localProxyPort"
      | "sshPort"
      | "remoteProxyPort"
      | "connectTimeoutSeconds"
      | "helperStartupTimeoutSeconds"
      | "reconnectIntervalSeconds",
    event: ChangeEvent<HTMLInputElement>,
  ) {
    const parsed = Number(event.currentTarget.value);
    updateDraft(key, Number.isFinite(parsed) ? parsed : 0);
  }

  function updateNoProxy(value: string) {
    updateDraft(
      "noProxy",
      value
        .split(",")
        .map((item) => item.trim())
        .filter(Boolean),
    );
  }

  function updateAppSetting<K extends keyof AppSettings>(key: K, value: AppSettings[K]) {
    setAppSettings((current) => ({ ...current, [key]: value }));
  }

  function updateDefaultProfileSetting<K extends keyof DefaultProfileSettings>(
    key: K,
    value: DefaultProfileSettings[K],
  ) {
    setAppSettings((current) => ({
      ...current,
      defaultProfile: {
        ...current.defaultProfile,
        [key]: value,
      },
    }));
  }

  function updateDefaultNumberSetting(
    key: DefaultNumberSettingKey,
    event: ChangeEvent<HTMLInputElement>,
  ) {
    const parsed = event.currentTarget.valueAsNumber;
    if (!Number.isFinite(parsed)) {
      return;
    }
    updateDefaultProfileSetting(key, clampDefaultNumberSetting(key, parsed));
  }

  function updateDefaultNoProxy(value: string) {
    updateDefaultProfileSetting(
      "noProxy",
      value
        .split(",")
        .map((item) => item.trim())
        .filter(Boolean),
    );
  }

  // Keeps the row of a new profile that has not been saved yet.
  function showStoredProfiles() {
    const stored = profilesOnDisk.current;
    const newId = unsavedNewId.current;
    setProfiles((current) => [
      ...stored,
      ...current.filter(({ id }) => id === newId && !stored.some((profile) => profile.id === id)),
    ]);
  }

  // Writes run one after another. Each builds its list when its turn comes, so that it
  // cannot bring back what an earlier one replaced or removed.
  function writeProfiles(change: (stored: Profile[]) => Profile[]) {
    const write = lastWrite.current.then(async () => {
      profilesOnDisk.current = await invoke<Profile[]>("save_profiles", {
        profiles: change(profilesOnDisk.current),
      });
      showStoredProfiles();
      return profilesOnDisk.current;
    });
    lastWrite.current = write.catch(() => undefined);
    return write;
  }

  // The caller updates the draft, because only it knows which edits were saved.
  async function persistProfiles(change: (stored: Profile[]) => Profile[], message: string) {
    setIsSaving(true);
    try {
      const saved = await writeProfiles(change);
      appendLog("INFO", message);
      void refreshTunnelStatuses(saved);
      return saved;
    } catch (error) {
      appendLog("ERROR", text.messages.saveProfilesFailed(displayError(error, text)));
      throw error;
    } finally {
      setIsSaving(false);
    }
  }

  async function persistReorderedProfiles(nextProfiles: Profile[]) {
    const order = new Map(nextProfiles.map((profile, index) => [profile.id, index]));
    const position = (profile: Profile) => order.get(profile.id) ?? order.size;
    setProfiles(nextProfiles);
    try {
      await writeProfiles((stored) => [...stored].sort((a, b) => position(a) - position(b)));
    } catch (error) {
      showStoredProfiles();
      const message = text.messages.saveProfilesFailed(displayError(error, text));
      appendLog("ERROR", message);
      // The rows jump back. The event shows why while the runtime log is hidden.
      void invoke("record_app_event", {
        level: "ERROR",
        category: "app",
        title: text.messages.reorderFailedTitle,
        message,
        profileId: null,
      }).catch(() => undefined);
    }
  }

  function reorderProfiles(sourceId: string, targetId: string) {
    if (!canReorderProfiles || sourceId === targetId) {
      return;
    }
    const fromIndex = profiles.findIndex((profile) => profile.id === sourceId);
    const toIndex = profiles.findIndex((profile) => profile.id === targetId);
    if (fromIndex < 0 || toIndex < 0) {
      return;
    }
    const nextProfiles = [...profiles];
    const [moved] = nextProfiles.splice(fromIndex, 1);
    nextProfiles.splice(toIndex, 0, moved);
    void persistReorderedProfiles(nextProfiles);
  }

  function moveProfile(profileId: string, direction: -1 | 1) {
    if (!canReorderProfiles) {
      return;
    }
    const index = profiles.findIndex((profile) => profile.id === profileId);
    if (index < 0) {
      return;
    }
    const targetIndex = index + direction;
    if (targetIndex < 0 || targetIndex >= profiles.length) {
      return;
    }
    const nextProfiles = [...profiles];
    [nextProfiles[index], nextProfiles[targetIndex]] = [
      nextProfiles[targetIndex],
      nextProfiles[index],
    ];
    void persistReorderedProfiles(nextProfiles);
  }

  function saveDraft() {
    const save: Promise<Profile | null> = writeDraft().finally(() => {
      if (pendingSave.current === save) {
        pendingSave.current = null;
      }
    });
    pendingSave.current = save;
    return save;
  }

  async function writeDraft() {
    if (!profilesLoaded) {
      return null;
    }
    const validationError = firstProfileValidationError(draftProfile, profiles, text);
    if (validationError) {
      appendLog("ERROR", text.messages.invalidProfile(validationError));
      return null;
    }
    setSaveError(null);
    let saved: Profile[];
    try {
      saved = await persistProfiles(
        (stored) =>
          stored.some((profile) => profile.id === draftProfile.id)
            ? stored.map((profile) => (profile.id === draftProfile.id ? draftProfile : profile))
            : [...stored, draftProfile],
        text.messages.profileSaved(displayProfileName(draftProfile.name, text)),
      );
    } catch (error) {
      if (latestDraft.current.id === draftProfile.id) {
        setSaveError(String(error));
        setIsEditorOpen(true);
      }
      return null;
    }
    const savedDraft = saved.find((profile) => profile.id === draftProfile.id) ?? null;
    if (unsavedNewId.current === draftProfile.id) {
      unsavedNewId.current = null;
    }
    // Edits made while the file was being written are still unsaved. An editor without
    // unsaved edits must never keep showing the replaced settings.
    if (
      savedDraft &&
      (settingsOf(latestDraft.current) === settingsOf(draftProfile) ||
        (latestDraft.current.id === savedDraft.id && !latestDirty.current))
    ) {
      setDraftProfile(savedDraft);
      setIsDirty(false);
    }
    return savedDraft;
  }

  async function createNewProfile() {
    if (!profilesLoaded) {
      return;
    }
    if (!(await leaveDraft())) {
      return;
    }

    const listedCount = latestProfiles.current.length;
    const profile = createProfile({
      ...defaultProfileOverrides(appSettings),
      name: text.profile.newName(listedCount + 1),
      remoteProxyPort: 27890 + listedCount,
    });
    unsavedNewId.current = profile.id;
    setSearchQuery("");
    setActiveSection("profiles");
    setProfiles((current) => [...current, profile]);
    setSelectedProfileId(profile.id);
    setSelectedIds([profile.id]);
    setDraftProfile(profile);
    setIsDirty(true);
    resetProxyState();
    resetKnownHostsState();
    setIsEditorOpen(true);
  }

  async function copyProfile() {
    if (!profilesLoaded || !hasSingleVisibleSelection) {
      return;
    }
    const selected = visibleSelectedProfiles[0];
    if (!(await leaveDraft())) {
      return;
    }

    const source = listedProfile(selected);
    const profile = editProfile(source, {
      id:
        typeof crypto !== "undefined" && "randomUUID" in crypto
          ? crypto.randomUUID()
          : `profile-${Date.now()}`,
      name: text.profile.cloneName(source.name),
      remoteProxyPort: source.remoteProxyPort + 1,
    });
    unsavedNewId.current = profile.id;
    setProfiles((current) => [...current, profile]);
    setSelectedProfileId(profile.id);
    setSelectedIds([profile.id]);
    setDraftProfile(profile);
    setIsDirty(true);
    resetProxyState();
    resetKnownHostsState();
    setIsEditorOpen(true);
  }

  // Returns the error if the shorter list could not be saved. The shown list stays unchanged then.
  async function deleteProfiles(targets: Profile[]): Promise<string | null> {
    if (!profilesLoaded || !targets.length) {
      return null;
    }
    if (targets.some((profile) => profile.id === latestDraft.current.id)) {
      // The write below waits for a running save, so the question does not have to.
      leaveRequest.current += 1;
      const proceed = await requestDiscardConfirm();
      if (!proceed) {
        return null;
      }
    }

    const active = targets.filter((profile) => isStoppableTunnelStatus(tunnelStatuses[profile.id]?.status));
    if (active.length && !(await stopProfiles(active))) {
      return null;
    }
    const targetIds = new Set(targets.map((profile) => profile.id));
    const message = text.messages.deletedProfiles(targets.length);
    // A new profile may be on its way to the disk.
    await lastWrite.current;
    if (profilesOnDisk.current.some((profile) => targetIds.has(profile.id))) {
      try {
        await persistProfiles(
          (stored) => stored.filter((profile) => !targetIds.has(profile.id)),
          message,
        );
      } catch (error) {
        return String(error);
      }
    } else {
      appendLog("INFO", message);
    }
    setProfiles((current) => current.filter((profile) => !targetIds.has(profile.id)));
    setSelectedIds((current) => current.filter((id) => !targetIds.has(id)));
    if (selectedConnectionId && targetIds.has(selectedConnectionId)) {
      setSelectedConnectionId(null);
    }
    if (unsavedNewId.current && targetIds.has(unsavedNewId.current)) {
      unsavedNewId.current = null;
    }
    if (targetIds.has(latestDraft.current.id)) {
      const nextSelectedProfile = profilesOnDisk.current[0] ?? null;
      setSelectedProfileId(nextSelectedProfile?.id ?? "");
      setDraftProfile(nextSelectedProfile ?? fallbackProfile);
      setIsDirty(false);
      setIsEditorOpen(false);
      resetProxyState();
      resetKnownHostsState();
      if (nextSelectedProfile) {
        void refreshKnownHostsStatus(nextSelectedProfile);
      }
    }
    return null;
  }

  function resetProxyState() {
    // A probe for a previous profile or endpoint must not validate the current draft.
    proxyRequest.current += 1;
    setProxyProbe(null);
    setProxyDiscovery(null);
  }

  async function probeLocalProxy() {
    const request = ++proxyRequest.current;
    setIsBusy(true);
    setIsProbingProxy(true);
    try {
      const result = await invoke<ProxyProbeResult>("probe_local_proxy", { profile: draftProfile });
      if (request !== proxyRequest.current) return;
      setProxyProbe(result);
      const verified = result.protocol && result.detail !== unverifiedProxyDetail;
      appendLog(verified ? "INFO" : "WARN", displayBackendDetail(result.detail, text));
    } catch (error) {
      if (request !== proxyRequest.current) return;
      const detail = text.messages.probeFailed(displayError(error, text));
      setProxyProbe({ reachable: false, protocol: null, detail });
      appendLog("ERROR", detail);
    } finally {
      setIsBusy(false);
      setIsProbingProxy(false);
    }
  }

  function applyProxyCandidate(candidate: LocalProxyCandidate) {
    proxyRequest.current += 1;
    setDraftProfile((current) => editProfile(current, {
      localProxyPort: candidate.port,
      localProxyProtocol: candidate.protocol,
      allowUnverifiedProxy: false,
    }));
    setIsDirty(true);
    setSaveError(null);
    setProxyProbe({
      reachable: true,
      protocol: candidate.protocol,
      detail: text.messages.adoptedProxy(candidate.host, candidate.port, candidate.source),
    });
  }

  async function applySshConfigHost(alias: string) {
    const chosenFor = latestDraft.current;
    const configHost = await chooseSshConfigHost(alias);
    const current = latestDraft.current;
    // A host typed during the read replaces the choice: the user, port and key of the
    // entry belong to another server.
    if (!configHost || current.id !== chosenFor.id || current.sshHost !== chosenFor.sshHost) {
      return;
    }
    // Any other field typed during the read keeps its new value.
    const unlessTyped = <K extends keyof Profile>(key: K, value: Profile[K]) =>
      current[key] === chosenFor[key] ? value : current[key];

    setDraftProfile(editProfile(current, {
      sshHost: configHost.hostName?.trim() || configHost.alias,
      sshUser: unlessTyped("sshUser", configHost.user?.trim() || current.sshUser),
      sshPort: unlessTyped("sshPort", configHost.port ?? current.sshPort),
      authMethod: unlessTyped("authMethod", configHost.identityFile ? "key" : current.authMethod),
      privateKeyPath: unlessTyped(
        "privateKeyPath",
        configHost.identityFile?.trim() || current.privateKeyPath,
      ),
    }));
    setIsDirty(true);
    setSaveError(null);
    resetProxyState();
    resetKnownHostsState();
  }

  async function discoverLocalProxy() {
    const request = ++proxyRequest.current;
    setIsBusy(true);
    setIsDiscoveringProxy(true);
    try {
      const result = await invoke<LocalProxyDiscoveryResult>("discover_local_proxies", {
        profile: draftProfile,
      });
      if (request !== proxyRequest.current) return;
      setProxyDiscovery(result);
      appendLog("INFO", displayBackendDetail(result.detail, text));
      if (result.candidates[0]) {
        applyProxyCandidate(result.candidates[0]);
      } else {
        setProxyProbe({ reachable: false, protocol: null, detail: result.detail });
      }
    } catch (error) {
      if (request !== proxyRequest.current) return;
      const detail = text.messages.discoverProxyFailed(displayError(error, text));
      setProxyProbe({ reachable: false, protocol: null, detail });
      appendLog("ERROR", detail);
    } finally {
      setIsBusy(false);
      setIsDiscoveringProxy(false);
    }
  }

  async function resolveSshPasswordSecret(profile: Profile) {
    if (profile.authMethod !== "password") {
      return undefined;
    }

    if (profile.rememberSshPassword) {
      try {
        const hasSavedPassword = await invoke<boolean>("has_saved_ssh_password", {
          profile,
        });
        if (hasSavedPassword) {
          return undefined;
        }
      } catch {
        // If the credential check fails, fall through to a one-time prompt so the user can still start.
      }
      appendLog("INFO", text.messages.savedPasswordMissing(displayProfileName(profile.name, text)));
    }

    return requestSshPassword(profile);
  }

  async function forgetSavedSshPassword(profile: Profile) {
    try {
      await invoke("forget_saved_ssh_password", { profileId: profile.id });
      appendLog("INFO", text.messages.forgotSavedPassword(displayProfileName(profile.name, text)));
    } catch (error) {
      appendLog("ERROR", text.messages.forgetSavedPasswordFailed(displayError(error, text)));
    }
  }

  async function startProfiles(targetProfiles = visibleSelectedProfiles) {
    let profilesToStart = targetProfiles.filter((profile) => {
      const status = tunnelStatuses[profile.id]?.status;
      return !isStoppableTunnelStatus(status) && status !== "stopping";
    });
    if (!profilesToStart.length) {
      return;
    }
    const invalidTarget = profilesToStart
      .map((profile) => (profile.id === draftProfile.id ? draftProfile : profile))
      .find((profile) => firstProfileValidationError(profile, profiles, text));
    if (invalidTarget) {
      const validationError = firstProfileValidationError(invalidTarget, profiles, text);
      appendLog("ERROR", text.messages.invalidProfile(validationError ?? invalidTarget.name));
      return;
    }
    // Only saving edits and collecting passwords require exclusive UI input.
    // Each SSH command manages its own row as soon as it is submitted.
    const needsSave = isDirty && profilesToStart.some((profile) => profile.id === draftProfile.id);
    const needsInput = needsSave || profilesToStart.some((profile) => profile.authMethod === "password");
    if (needsInput) {
      setIsBusy(true);
    }
    try {
      if (needsSave) {
        const savedDraft = await saveDraft();
        if (!savedDraft) {
          appendLog("ERROR", text.messages.saveBeforeStartFailed);
          return;
        }
        profilesToStart = profilesToStart.map((profile) =>
          profile.id === savedDraft.id ? savedDraft : profile,
        );
      }

      for (const profile of profilesToStart) {
        const target = profile.id === draftProfile.id && !isDirty ? draftProfile : profile;
        appendLog("INFO", text.messages.startingProfile(displayProfileName(target.name, text)));
        const authSecret = await resolveSshPasswordSecret(target);
        if (authSecret === null) {
          appendLog("WARN", text.messages.passwordCancelled(displayProfileName(target.name, text)));
          continue;
        }
        void startProfile(target, authSecret);
      }
    } finally {
      if (needsInput) {
        setIsBusy(false);
      }
      void refreshTunnelLogs();
    }
  }

  async function startProfile(profile: Profile, authSecret?: string) {
    const password = profile.authMethod === "password";
    const finish = beginTunnelCommand(profile.id, {
      status: password ? "authenticating" : "connecting",
      detail: password ? text.table.tunnelAuthenticatingDetail : text.table.tunnelConnectingDetail,
      pid: null,
    });
    try {
      const status = await invoke<TunnelStatus>("start_tunnel", { profile, authSecret });
      if (finish(status) && status.status !== "connecting" && status.status !== "authenticating") {
        appendLog("INFO", displayBackendDetail(status.detail, text));
      }
    } catch (error) {
      const detail = text.messages.startFailed(displayError(error, text));
      if (finish({ status: "failed", detail, pid: null })) {
        appendLog("ERROR", detail);
      }
    }
  }

  async function stopProfiles(targetProfiles = visibleSelectedProfiles) {
    const results = await Promise.all(targetProfiles.map(async (profile) => {
      const finish = beginTunnelCommand(profile.id, {
        status: "stopping",
        detail: text.table.tunnelStoppingDetail,
        pid: null,
      });
      try {
        const status = await invoke<TunnelStatus>("stop_tunnel", { profileId: profile.id });
        if (finish(status)) {
          appendLog(
            "INFO",
            `${displayProfileName(profile.name, text)} ${displayBackendDetail(status.detail, text)}`,
          );
        }
        return status.status === "stopped";
      } catch (error) {
        const detail = text.messages.stopFailed(displayError(error, text));
        if (finish({ status: "failed", detail, pid: null })) {
          appendLog("ERROR", detail);
        }
        return false;
      }
    }));
    void refreshTunnelLogs();
    return results.every(Boolean);
  }

  async function copyServerCommand(target?: Profile): Promise<boolean> {
    const profile = target ?? draftProfile;
    const command = target ? buildServerCommand(target) : serverCommand;
    try {
      await navigator.clipboard.writeText(command);
      appendLog("INFO", text.messages.copiedServerCommand(displayProfileName(profile.name, text)));
      return true;
    } catch (error) {
      appendLog("ERROR", text.messages.copyServerCommandFailed(displayError(error, text)));
      return false;
    }
  }

  async function copySshCommand(target?: Profile): Promise<boolean> {
    const profile = target ?? draftProfile;
    const command = target ? buildSshPreview(target, tunnelStatuses[target.id]) : sshPreview;
    if (!command) {
      return false;
    }
    try {
      await navigator.clipboard.writeText(command);
      appendLog("INFO", text.messages.copiedSshCommand(displayProfileName(profile.name, text)));
      return true;
    } catch (error) {
      appendLog("ERROR", text.messages.copySshCommandFailed(displayError(error, text)));
      return false;
    }
  }

  function statusClass(profile: Profile) {
    return tunnelStatuses[profile.id]?.status ?? "stopped";
  }

  async function toggleFloatingWindow() {
    try {
      await invoke("toggle_floating_window");
    } catch (error) {
      appendLog("WARN", text.messages.readStatusFailed(displayError(error, text)));
    }
  }

  function closeEditor() {
    leaveRequest.current += 1;
    setIsEditorOpen(false);
  }

  function changeSection(section: SectionKey) {
    leaveRequest.current += 1;
    setActiveSection(section);
    if (section === "logs" || section === "settings") {
      setIsEditorOpen(false);
    }
  }

  function viewProfileLogs(profile: Profile) {
    setLogProfileFilter(profile.id);
    changeSection("logs");
  }

  async function toggleStartOnBoot() {
    const nextValue = !appSettings.startOnBoot;
    setIsStartupSyncing(true);
    try {
      if (nextValue) {
        await enableAutostart();
      } else {
        await disableAutostart();
      }
      updateAppSetting("startOnBoot", nextValue);
    } catch (error) {
      appendLog("ERROR", text.messages.updateAutostartFailed(displayError(error, text)));
      try {
        const enabled = await isAutostartEnabled();
        updateAppSetting("startOnBoot", enabled);
      } catch {
        updateAppSetting("startOnBoot", !nextValue);
      }
    } finally {
      setIsStartupSyncing(false);
    }
  }

  async function toggleSilentStartOnBoot() {
    const nextValue = !appSettings.silentStartOnBoot;
    setIsStartupSyncing(true);
    try {
      const preferences = await invoke<StartupPreferences>("set_startup_preferences", {
        preferences: { silentStartOnBoot: nextValue },
      });
      updateAppSetting("silentStartOnBoot", preferences.silentStartOnBoot);
    } catch (error) {
      appendLog("ERROR", text.messages.updateAutostartFailed(displayError(error, text)));
    } finally {
      setIsStartupSyncing(false);
    }
  }
  return {
    activeSection, appSettings, resolvedColorMode, profiles, profilesLoaded, isLoadingProfiles,
    loadProfilesError, selectedProfileId, selectedIds,
    selectedConnection, selectedConnectionId, selectedConnectionStatus, isSelectedConnectionRunning,
    draftProfile, isDirty, isSaving, saveError, isEditorOpen, editorTab, searchQuery, tunnelStatuses,
    sshConfigHosts, knownHostsStatus, hostKeyScan, proxyProbe, proxyDiscovery, isBusy,
    isProbingProxy, isDiscoveringProxy,
    isScanningHostKey, isTrustingHostKey, isStartupSyncing, isExportingLogs, isPreviewingLogs,
    lastLogExport, logPreview, logStorageInfo, appEvents,
    isExportingDiagnosticBundle, lastDiagnosticBundle,
    isCheckingForUpdate, isInstallingUpdate, availableUpdate, updateStatusMessage,
    runtimeLogMode, logLevelFilter, logProfileFilter, logFromDateTime, logToDateTime,
    isFloatingVisible,
    passwordPrompt, passwordValue, text,
    visibleProfiles, renderedLogLines, runtimeLogLines, draftValidationError, visibleSelectedProfiles,
    invalidSelectedProfileNames, runningCount, serverCommand, sshPreview, hostKeyScanMatchesDraft,
    pendingHostKeyReplace, pendingDiscardChange,
    isWorkspaceSection, showInlineLogs, canShowEditor, canShowConnectionDetails, isRightPanelOpen,
    hasVisibleSelection, hasSingleVisibleSelection, canReorderProfiles,
    setEditorTab, closeEditor, setSearchQuery, setRuntimeLogMode, setLogProfileFilter,
    setLogFromDateTime, setLogToDateTime,
    setPasswordValue, appendLog, changeSection, toggleStartOnBoot, updateAppSetting,
    updateDefaultProfileSetting, updateDefaultNumberSetting, updateDefaultNoProxy, createNewProfile,
    startProfiles, stopProfiles, editSelectedProfile, copyProfile, deleteProfiles,
    toggleSelectAll, toggleSelected, selectProfile, selectConnection, clearSelectedConnection,
    reorderProfiles, moveProfile, retryLoadProfiles,
    openProfileEditor, viewProfileLogs, statusClass, exportLogs, previewLogs, setLogPreview,
    openLastLogExportFolder, exportDiagnosticBundle, openLastDiagnosticBundleFolder,
    checkForUpdates, installAvailableUpdate,
    toggleFloatingWindow,
    clearLogs, toggleLogLevel, toggleSilentStartOnBoot, updateDraft, updateNumberField,
    updateNoProxy, probeLocalProxy,
    discoverLocalProxy, applyProxyCandidate, applySshConfigHost, scanHostKeys, trustScannedHostKeys,
    confirmHostKeyReplace, cancelHostKeyReplace,
    confirmDiscardChange, cancelDiscardChange,
    forgetSavedSshPassword, copySshCommand, copyServerCommand, saveDraft, submitSshPassword,
    cancelSshPassword,
  };
}

export type AppController = ReturnType<typeof useAppController>;
