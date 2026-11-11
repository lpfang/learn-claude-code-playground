"use client";

import { useEffect, useState } from "react";
import { api } from "./api";

interface Entry {
  path: string;
  type: "file" | "dir" | "link";
  size?: number;
  target?: string;
}

interface FileContent {
  path: string;
  size: number;
  binary: boolean;
  truncated?: boolean;
  content: string | null;
}

const fmt = (n?: number) => (n == null ? "" : n < 1024 ? `${n} B` : `${(n / 1024).toFixed(1)} KB`);

/** Workspace tree; refreshes whenever a new event arrives (tick) and every few seconds. */
export function Files({ sid, tick }: { sid: string; tick: number }) {
  const [entries, setEntries] = useState<Entry[]>([]);
  const [open, setOpen] = useState<FileContent | null>(null);

  useEffect(() => {
    let alive = true;
    const load = () =>
      api<{ entries: Entry[] }>(`/api/runs/${sid}/files`)
        .then((r) => alive && setEntries(r.entries))
        .catch(() => {});
    load();
    const t = setInterval(load, 4000);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, [sid, tick]);

  const show = async (path: string) => setOpen(await api<FileContent>(`/api/runs/${sid}/file?path=${encodeURIComponent(path)}`));

  const visible = entries.filter((e) => !e.path.startsWith(".git/"));

  return (
    <div className="files">
      <div className="panel-title">
        📁 工作区 <span className="muted small">/workspace · {visible.length} 项</span>
      </div>
      <div className="files-body">
        <ul className="tree">
          {visible.map((e) => {
            const depth = e.path.split("/").length - 1;
            const name = e.path.split("/").pop();
            return (
              <li
                key={e.path}
                style={{ paddingLeft: 8 + depth * 14 }}
                className={e.type + (open?.path === e.path ? " sel" : "")}
                onClick={() => e.type === "file" && show(e.path)}
              >
                {e.type === "dir" ? "▸ " : e.type === "link" ? "↪ " : "· "}
                {name}
                {e.type === "dir" && "/"}
                <span className="muted small"> {e.type === "link" ? `→ ${e.target}` : fmt(e.size)}</span>
              </li>
            );
          })}
          {visible.length === 0 && <li className="muted">（空）</li>}
        </ul>
        {open && (
          <div className="preview">
            <div className="preview-head">
              <code>{open.path}</code>
              <span className="muted small">{fmt(open.size)}{open.truncated ? "（已截断）" : ""}</span>
              <span className="grow" />
              <button className="link" onClick={() => setOpen(null)}>关闭</button>
            </div>
            <pre>{open.binary ? "（二进制文件）" : open.content}</pre>
          </div>
        )}
      </div>
    </div>
  );
}
