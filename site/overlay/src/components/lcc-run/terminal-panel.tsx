"use client";

import { useState } from "react";
import { useLocale } from "@/lib/i18n";
import { Terminal } from "./terminal";
import { ShellTerminal } from "./shell-terminal";

interface Props {
  sid: string;
  exitText: (code: number | null) => string;
  onReady: (send: (data: string) => void) => void;
  onExit: () => void;
  stopped: boolean;
}

export function TerminalPanel({ sid, exitText, onReady, onExit, stopped }: Props) {
  const locale = useLocale();
  const zh = locale === "zh";
  const [view, setView] = useState<"agent" | "shell">("agent");
  const [shellStarted, setShellStarted] = useState(false);
  const [popupBlocked, setPopupBlocked] = useState(false);

  function popOut() {
    const popup = window.open(
      `/${locale}/shell/?sid=${encodeURIComponent(sid)}`,
      `lcc-shell-${sid}`,
      "popup,width=960,height=640",
    );
    setPopupBlocked(!popup);
    if (popup) {
      popup.opener = null;
      popup.focus();
    }
  }

  return (
    <div className="terminal-panel">
      <div className="terminal-toolbar">
        <div role="group" aria-label={zh ? "选择终端" : "Choose terminal"}>
          <button type="button" aria-pressed={view === "agent"} onClick={() => setView("agent")}>Agent</button>
          <button type="button" aria-pressed={view === "shell"} disabled={stopped && !shellStarted} onClick={() => { setShellStarted(true); setView("shell"); }}>Shell</button>
        </div>
        <span className="muted small">{zh ? "Shell 与 Agent 共享 /workspace" : "Shell and Agent share /workspace"}</span>
        <span className="grow" />
        <button type="button" disabled={stopped} onClick={popOut}>{zh ? "弹出 Shell ↗" : "Pop out Shell ↗"}</button>
      </div>
      {popupBlocked && <div className="error">{zh ? "窗口被浏览器拦截，请允许本站弹出窗口后重试。" : "Popup blocked. Allow popups for this site and try again."}</div>}
      <div className="terminal-pane" hidden={view !== "agent"}>
        <Terminal sid={sid} exitText={exitText} onReady={onReady} onExit={onExit} />
      </div>
      {shellStarted && <div className="terminal-pane" hidden={view !== "shell"}><ShellTerminal sid={sid} /></div>}
    </div>
  );
}
