"use client";

import { useEffect, useRef } from "react";

interface Props {
  sid: string;
  mode?: "agent" | "shell";
  exitText: (code: number | null) => string;
  onReady: (send: (data: string) => void) => void;
  onExit: () => void;
}

/** xterm.js <-> WebSocket <-> sandbox TTY. xterm is imported lazily because
 *  the site is statically pre-rendered, where `window` does not exist. */
export function Terminal({ sid, mode = "agent", exitText, onReady, onExit }: Props) {
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let disposed = false;
    let revoked = false;
    let exited = false;
    let cleanup = () => {};

    (async () => {
      const [{ Terminal: XTerm }, { FitAddon }] = await Promise.all([
        import("@xterm/xterm"),
        import("@xterm/addon-fit"),
      ]);
      if (disposed || !box.current) return;

      const term = new XTerm({
        fontFamily: '"SF Mono", Menlo, Consolas, "Courier New", monospace',
        fontSize: 13,
        cursorBlink: true,
        scrollback: 5000,
        theme: { background: "#0f1115", foreground: "#e6e6e6" },
      });
      const fit = new FitAddon();
      term.loadAddon(fit);
      term.open(box.current);
      fit.fit();

      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      const ws = new WebSocket(`${proto}//${location.host}/api/runs/${sid}/tty?mode=${mode}`);
      ws.binaryType = "arraybuffer";
      const send = (d: string) => {
        if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ t: "i", d }));
      };
      const resize = () => {
        fit.fit();
        if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ t: "r", r: term.rows, c: term.cols }));
      };

      ws.onopen = () => {
        resize();
        onReady(send);
      };
      ws.onmessage = (m) => {
        if (typeof m.data === "string") {
          const msg = JSON.parse(m.data);
          if (msg.t === "revoked") {
            revoked = true;
            term.write(`\r\n\x1b[33m${msg.reason}\x1b[0m\r\n`);
            return;
          }
          if (msg.t === "exit") {
            exited = true;
            if (msg.reason) term.write(`\r\n\x1b[33m${msg.reason}\x1b[0m`);
            term.write(`\r\n\x1b[90m[${exitText(msg.code ?? null)}]\x1b[0m\r\n`);
            onExit();
          }
        } else {
          term.write(new Uint8Array(m.data));
        }
      };
      ws.onclose = (e) => {
        if (mode === "shell" && !disposed && !exited) onExit();
        if (e.code >= 4400 && !revoked) term.write(`\r\n\x1b[31m[connection refused: ${e.code}]\x1b[0m\r\n`);
      };
      const sub = term.onData(send);
      const ro = new ResizeObserver(() => resize());
      ro.observe(box.current);

      cleanup = () => {
        ro.disconnect();
        sub.dispose();
        ws.close();
        term.dispose();
      };
    })();

    return () => {
      disposed = true;
      cleanup();
    };
  }, [sid, mode]);

  return (
    <div className="term">
      <div className="term-inner" ref={box} />
    </div>
  );
}
