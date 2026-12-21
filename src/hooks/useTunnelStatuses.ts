import { useEffect, useRef, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import type { LocaleText } from "../i18n/localeText";
import { displayError } from "../lib/display";
import { FAILED_TUNNEL_STATUS_HOLD_MS, type Profile, type TunnelStatus } from "../types/domain";

type TunnelStatusChangedEvent = { profileId: string; status: TunnelStatus };
type Snapshot = { status: TunnelStatus; pending: boolean; failedUntil: number };

export function useTunnelStatuses(
  text: LocaleText,
  onConnected?: (profileId: string, lastConnectedAt: number) => void,
) {
  const [tunnelStatuses, setTunnelStatuses] = useState<Record<string, TunnelStatus>>({});
  const latest = useRef(new Map<string, Snapshot>());
  const polls = useRef(new Map<string, symbol>());
  const textRef = useRef(text);
  useEffect(() => {
    textRef.current = text;
  }, [text]);

  function publish(profileId: string, status: TunnelStatus, pending = false) {
    const previous = latest.current.get(profileId)?.status;
    const next = {
      status,
      pending,
      failedUntil: status.status === "failed" ? Date.now() + FAILED_TUNNEL_STATUS_HOLD_MS : 0,
    };
    latest.current.set(profileId, next);
    polls.current.delete(profileId);
    setTunnelStatuses((current) => ({ ...current, [profileId]: status }));
    if (
      status.status === "running" && status.lastConnectedAt &&
      previous?.lastConnectedAt !== status.lastConnectedAt
    ) {
      onConnected?.(profileId, status.lastConnectedAt);
    }
    return next;
  }

  // Each command owns its provisional snapshot only until a newer action or event arrives.
  function beginTunnelCommand(profileId: string, provisional: TunnelStatus) {
    const request = publish(profileId, provisional, true);
    return (result: TunnelStatus) => {
      if (latest.current.get(profileId) !== request) {
        return false;
      }
      publish(profileId, result);
      return true;
    };
  }

  useEffect(() => {
    let disposed = false;
    const subscription = listen<TunnelStatusChangedEvent>("sshnet-status-changed", ({ payload }) => {
      if (disposed || !payload?.profileId || !payload.status) {
        return;
      }
      const { profileId, status } = payload;
      const current = latest.current.get(profileId);
      if (current?.pending && current.status.status === "stopping" && status.status !== "stopped") {
        return;
      }
      publish(profileId, status);
    });
    return () => {
      disposed = true;
      void subscription.then((unlisten) => unlisten());
      latest.current.clear();
      polls.current.clear();
    };
  }, []);

  async function refreshTunnelStatus(profile: Profile) {
    const profileId = profile.id;
    const request = Symbol();
    polls.current.set(profileId, request);
    let status: TunnelStatus;
    try {
      status = await invoke<TunnelStatus>("get_tunnel_status", { profileId });
    } catch (error) {
      const currentText = textRef.current;
      status = {
        status: "failed",
        detail: currentText.messages.readStatusFailed(displayError(error, currentText)),
        pid: null,
        lastConnectedAt: profile.lastConnectedAt,
      };
    }
    // A newer poll, a command, or an event for this profile invalidates this reply.
    if (polls.current.get(profileId) !== request) {
      return;
    }
    const current = latest.current.get(profileId);
    if (current?.pending && (current.status.status === "stopping" || status.status !== "running")) {
      return;
    }
    if (status.status === "stopped" && current && current.failedUntil > Date.now()) {
      return;
    }
    publish(profileId, status);
  }

  function refreshTunnelStatuses(profiles: Profile[]) {
    for (const profile of profiles) {
      void refreshTunnelStatus(profile);
    }
  }

  return { tunnelStatuses, refreshTunnelStatuses, beginTunnelCommand };
}
