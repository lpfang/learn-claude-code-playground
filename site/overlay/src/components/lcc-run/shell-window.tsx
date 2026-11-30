"use client";

import { useEffect, useState } from "react";
import { useLocale } from "@/lib/i18n";
import { api } from "./api";
import { ShellTerminal } from "./shell-terminal";
import "@xterm/xterm/css/xterm.css";
import "./run.css";

export function ShellWindow() {
  const zh = useLocale() === "zh";
  const [sid, setSid] = useState<string | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const id = new URLSearchParams(window.location.search).get("sid") || "";
    if (!/^r[0-9a-f]{16}$/.test(id)) {
      setError("Invalid session ID");
      return;
    }
    let alive = true;
    api("/api/me")
      .then(() => { if (alive) setSid(id); })
      .catch((e: Error) => { if (alive) setError(e.message); });
    return () => { alive = false; };
  }, []);
  return (
    <div className="lcc-root shell-window">
      <div className="terminal-toolbar">
        <strong>Shell</strong>
        {sid && <code>{sid}</code>}
        <span className="muted small">{zh ? "独立终端 · 与 Agent 共享 /workspace" : "Independent terminal · shared /workspace"}</span>
      </div>
      {error ? <div className="error">{error}</div> : sid ? <ShellTerminal sid={sid} /> : <p>{zh ? "连接中…" : "Connecting…"}</p>}
    </div>
  );
}
