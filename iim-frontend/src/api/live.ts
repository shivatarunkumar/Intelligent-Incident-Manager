import { useEffect, useRef, useState } from "react";
import type { AgentEvent, AgentStatus } from "./types";

/** Server-Sent Events from /api/applications/:appId/live. The browser reconnects by itself if the stream drops. */
export function useLiveStream(
  appId: string,
  onEvent: (e: AgentEvent) => void,
  onStatus: (s: AgentStatus) => void,
): boolean {
  const [connected, setConnected] = useState(false);
  const handlers = useRef({ onEvent, onStatus });
  handlers.current = { onEvent, onStatus };

  useEffect(() => {
    const source = new EventSource(`/api/applications/${encodeURIComponent(appId)}/live`);
    source.onopen = () => setConnected(true);
    source.onerror = () => setConnected(false);
    source.addEventListener("agent_event", (m) => handlers.current.onEvent(JSON.parse((m as MessageEvent).data)));
    source.addEventListener("agent_status", (m) => handlers.current.onStatus(JSON.parse((m as MessageEvent).data)));
    return () => source.close();
  }, [appId]);

  return connected;
}
