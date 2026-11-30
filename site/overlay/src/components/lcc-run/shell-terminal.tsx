"use client";

import { useState } from "react";
import { useLocale } from "@/lib/i18n";
import { Terminal } from "./terminal";

export function ShellTerminal({ sid }: { sid: string }) {
  const zh = useLocale() === "zh";
  const [generation, setGeneration] = useState(0);
  const [ended, setEnded] = useState(false);
  return (
    <div className="shell-terminal">
      {ended && (
        <div className="shell-ended">
          <span>{zh ? "Shell 已断开。沙箱运行时可重新连接。" : "Shell disconnected. Reconnect while the sandbox is running."}</span>
          <button type="button" onClick={() => { setEnded(false); setGeneration((n) => n + 1); }}>
            {zh ? "重新连接" : "Reconnect"}
          </button>
        </div>
      )}
      <Terminal
        key={generation}
        sid={sid}
        mode="shell"
        exitText={(code) => zh ? `Shell 已结束${code == null ? "" : `，退出码 ${code}`}` : `Shell ended${code == null ? "" : ` (exit ${code})`}`}
        onReady={() => {}}
        onExit={() => setEnded(true)}
      />
    </div>
  );
}
