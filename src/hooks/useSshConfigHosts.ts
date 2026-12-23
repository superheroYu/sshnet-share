import { useEffect, useRef, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import type { SshConfigHost } from "../types/domain";
import type { LocaleText } from "../i18n/localeText";
import { displayError } from "../lib/display";

const SSH_CONFIG_POLL_MS = 2500;

type UseSshConfigHostsParams = {
  // The profile in the open editor, or null while the editor is closed.
  editedProfileId: string | null;
  text: LocaleText;
  appendLog: (level: "INFO" | "WARN" | "ERROR", message: string) => void;
};

// Follows ~/.ssh/config while the editor is open. Saved profiles never change by themselves:
// their passwords and restart records belong to one user, host and port.
export function useSshConfigHosts({ editedProfileId, text, appendLog }: UseSshConfigHostsParams) {
  const [sshConfigHosts, setSshConfigHosts] = useState<SshConfigHost[]>([]);
  // The ref already holds a new list when code continues after an await.
  const latestHosts = useRef(sshConfigHosts);
  const lastRequest = useRef(0);
  // The request that delivered the current list.
  const listedRequest = useRef(0);
  const runningReads = useRef(0);
  const loggedErrors = useRef(new Set<string>());
  // Counts the choices. Leaving the editor or its profile withdraws a pending one.
  const choiceRequest = useRef(0);
  const textRef = useRef(text);

  useEffect(() => {
    textRef.current = text;
  }, [text]);

  // Resolves to false if the file could not be read, so that the list may be out of date.
  async function readHosts(): Promise<boolean> {
    const request = ++lastRequest.current;
    runningReads.current += 1;
    try {
      const hosts = await invoke<SshConfigHost[]>("list_ssh_config_hosts");
      // Reads can overtake each other. An older answer must not replace a newer list.
      if (request < listedRequest.current) {
        return true;
      }
      listedRequest.current = request;
      loggedErrors.current.clear();
      // Rendering an unchanged list would reset the highlighted entry of an open dropdown.
      if (JSON.stringify(hosts) !== JSON.stringify(latestHosts.current)) {
        latestHosts.current = hosts;
        setSshConfigHosts(hosts);
      }
      return true;
    } catch (error) {
      // A newer read has already delivered the list.
      if (request < listedRequest.current) {
        return true;
      }
      // The last good list stays. Repeated reads must not repeat the same warning.
      if (!loggedErrors.current.has(String(error))) {
        loggedErrors.current.add(String(error));
        appendLog(
          "WARN",
          textRef.current.messages.loadSshConfigHostsFailed(displayError(error, textRef.current)),
        );
      }
      return false;
    } finally {
      runningReads.current -= 1;
    }
  }

  // The first list is ready before the editor opens.
  useEffect(() => {
    void readHosts();
  }, []);

  useEffect(() => {
    if (editedProfileId === null) {
      return;
    }
    const refresh = () => void readHosts();
    const refreshWhenVisible = () => {
      if (!document.hidden) {
        refresh();
      }
    };
    refresh();
    const timer = window.setInterval(() => {
      // Reads must not pile up on a slow disk.
      if (!document.hidden && runningReads.current === 0) {
        refresh();
      }
    }, SSH_CONFIG_POLL_MS);
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refreshWhenVisible);
    return () => {
      choiceRequest.current += 1;
      window.clearInterval(timer);
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refreshWhenVisible);
    };
  }, [editedProfileId]);

  // The event tells what happened to a choice while the runtime log is hidden.
  // Logs can be exported, so the texts do not name the host.
  function reportChoice(title: string, message: string) {
    appendLog("WARN", message);
    void invoke("record_app_event", {
      level: "WARN",
      category: "app",
      title,
      message,
      profileId: null,
    }).catch(() => undefined);
  }

  // Returns the entry as the file has it now, or as last listed if the file cannot be read.
  // Returns null if the entry is gone, or if the user has moved on during the read.
  async function chooseSshConfigHost(alias: string): Promise<SshConfigHost | null> {
    const request = ++choiceRequest.current;
    const isCurrent = await readHosts();
    if (request !== choiceRequest.current) {
      return null;
    }
    const { messages } = textRef.current;
    const host = latestHosts.current.find((item) => item.alias === alias);
    if (!host) {
      reportChoice(messages.sshConfigHostGoneTitle, messages.sshConfigHostGone);
      return null;
    }
    if (!isCurrent) {
      reportChoice(messages.sshConfigStaleTitle, messages.sshConfigStale);
    }
    return host;
  }

  return { sshConfigHosts, chooseSshConfigHost };
}
