"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { useLocale } from "@/lib/i18n";
import { api, ApiError, type GatewayEvent } from "./api";
import { TerminalPanel } from "./terminal-panel";
import { Inspector } from "./inspector";
import { Files } from "./files";
import "@xterm/xterm/css/xterm.css";
import "./run.css";

interface ChapterMeta {
  id: string;
  dir: string;
  verified: boolean;
  prompts: string[];
  observe: string[];
}

interface Run {
  sid: string;
  chapter: string;
  status: "starting" | "running" | "stopped" | "closed";
}

const TEXT = {
  zh: {
    loginTitle: "登录后运行",
    loginHint: "运行会启动一个隔离沙箱，并使用服务器的模型额度，所以需要账号。阅读、模拟、源码不需要登录。",
    username: "用户名",
    password: "密码",
    login: "登录",
    loggingIn: "登录中…",
    logout: "退出",
    startTitle: (f: string) => `在隔离沙箱里运行 ${f}`,
    startHint:
      "启动后会得到一个真实终端，里面跑的就是本章原版代码，一行没改。每次模型调用都会出现在下方的「检查器」里：可以看到 harness 往 messages[] 里放了什么、模型回了什么。",
    tryThese: "可以试试这些任务",
    unverified: "⚠ 本章还没有用当前模型完整验证过，可能会遇到不兼容的行为。",
    start: "▶ 启动沙箱",
    starting: "正在启动沙箱…",
    running: "运行中",
    exited: "已退出",
    restart: "↻ 重启进程",
    end: "⏹ 结束会话",
    endHint: "销毁沙箱容器；工作区和检查器记录保留",
    observe: "👀 这一章要观察什么",
    sendHint: "发送到终端",
    exitText: (c: number | null) => `进程已退出${c != null ? `，退出码 ${c}` : ""}。点「重启进程」可以在同一工作区重新运行`,
    loading: "加载中…",
    meFailed: "暂时连不上服务器，这不是登录问题。",
    retry: "重试",
  },
  en: {
    loginTitle: "Sign in to run",
    loginHint: "Running starts an isolated sandbox and uses the server's model quota, so it needs an account. Reading, simulator and source are open to everyone.",
    username: "Username",
    password: "Password",
    login: "Sign in",
    loggingIn: "Signing in…",
    logout: "Sign out",
    startTitle: (f: string) => `Run ${f} in an isolated sandbox`,
    startHint:
      "You get a real terminal running this chapter's original code, unmodified. Every model call shows up in the Inspector below: what the harness put into messages[] and what the model answered.",
    tryThese: "Things to try",
    unverified: "⚠ This chapter has not been fully verified with the current model yet.",
    start: "▶ Start sandbox",
    starting: "Starting sandbox…",
    running: "running",
    exited: "exited",
    restart: "↻ Restart",
    end: "⏹ End session",
    endHint: "Destroys the container; workspace and inspector history are kept",
    observe: "👀 What to watch in this chapter",
    sendHint: "Send to terminal",
    exitText: (c: number | null) => `process exited${c != null ? ` with code ${c}` : ""}. Use Restart to run again in the same workspace`,
    loading: "Loading…",
    meFailed: "Can't reach the server right now. This is not a login problem.",
    retry: "Retry",
  },
};

function Login({ t, onLogin }: { t: (typeof TEXT)["zh"]; onLogin: (u: string) => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const r = await api<{ username: string }>("/api/login", { method: "POST", body: JSON.stringify({ username, password }) });
      onLogin(r.username);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="card login" onSubmit={submit}>
      <h3>{t.loginTitle}</h3>
      <p className="muted">{t.loginHint}</p>
      <label>
        {t.username}
        <input value={username} onChange={(e) => setUsername(e.target.value)} autoComplete="username" />
      </label>
      <label>
        {t.password}
        <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" />
      </label>
      {error && <div className="error">{error}</div>}
      <button className="primary" disabled={busy || !username || !password}>
        {busy ? t.loggingIn : t.login}
      </button>
    </form>
  );
}

export function RunTab({ version }: { version: string }) {
  const locale = useLocale();
  const t = locale === "zh" ? TEXT.zh : TEXT.en;
  const [user, setUser] = useState<string | null | undefined>(undefined);
  const [meta, setMeta] = useState<ChapterMeta | null>(null);
  const [runs, setRuns] = useState<Run[] | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [exited, setExited] = useState(false);
  const [termKey, setTermKey] = useState(0);
  const [events, setEvents] = useState<GatewayEvent[]>([]);
  const sendRef = useRef<((s: string) => void) | null>(null);

  // Only a 401 means "not logged in"; network errors and 5xx are shown as a
  // service problem with a retry, so users aren't sent to the login form.
  const [meError, setMeError] = useState("");
  const checkMe = useCallback(() => {
    setMeError("");
    setUser(undefined);
    api<{ username: string }>("/api/me")
      .then((u) => setUser(u.username))
      .catch((e) => {
        if (e instanceof ApiError && e.status === 401) setUser(null);
        else setMeError(e instanceof Error ? e.message : String(e));
      });
  }, []);
  useEffect(checkMe, [checkMe]);

  const load = useCallback(async () => {
    const all = await api<Run[]>("/api/runs");
    setRuns(all.filter((r) => r.chapter === version));
  }, [version]);

  useEffect(() => {
    if (!user) return;
    api<ChapterMeta[]>("/api/chapters").then((cs) => setMeta(cs.find((c) => c.id === version) || null));
    load().catch((e) => setError(e.message));
  }, [user, version, load]);

  const active = runs?.find((r) => r.status === "running" || r.status === "stopped");

  useEffect(() => {
    if (!active) return;
    setEvents([]);
    const es = new EventSource(`/api/runs/${active.sid}/events`);
    es.onmessage = (m) => {
      const ev = JSON.parse(m.data) as GatewayEvent;
      setEvents((prev) => (prev.some((p) => p.seq === ev.seq) ? prev : [...prev, ev]));
    };
    return () => es.close();
  }, [active?.sid]);

  async function act(fn: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await fn();
      await load();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const fresh = () => {
    setExited(false);
    setTermKey((k) => k + 1);
  };
  const start = () => act(() => api("/api/runs", { method: "POST", body: JSON.stringify({ chapter: version }) }).then(fresh));
  const restart = () => act(() => api(`/api/runs/${active!.sid}/restart`, { method: "POST" }).then(fresh));
  const close = () => act(() => api(`/api/runs/${active!.sid}`, { method: "DELETE" }));
  const logout = async () => {
    await api("/api/logout", { method: "POST" });
    setUser(null);
    setRuns(null);
  };

  let body;
  if (meError) body = (
    <div className="pad">
      <div className="error">{t.meFailed}（{meError}）</div>
      <button onClick={checkMe}>{t.retry}</button>
    </div>
  );
  else if (user === undefined) body = <div className="muted pad">{t.loading}</div>;
  else if (user === null) body = <Login t={t} onLogin={setUser} />;
  else if (runs === null) body = <div className="muted pad">{t.loading}</div>;
  else if (!active) {
    const prompts = meta?.prompts || [];
    body = (
      <div className="card">
        <h3>{t.startTitle(`${meta?.dir || version}/code.py`)}</h3>
        <p className="muted">{t.startHint}</p>
        {prompts.length > 0 && (
          <>
            <h4>{t.tryThese}</h4>
            <ul>{prompts.map((p) => <li key={p}>{p}</li>)}</ul>
          </>
        )}
        {meta && !meta.verified && <p className="warn">{t.unverified}</p>}
        {error && <div className="error">{error}</div>}
        <button className="primary" onClick={start} disabled={busy}>
          {busy ? t.starting : t.start}
        </button>
      </div>
    );
  } else {
    const stopped = exited || active.status === "stopped";
    body = (
      <div className="run-grid">
        <section className="run-left">
          <div className="toolbar">
            <span className={"status " + (stopped ? "off" : "on")}>{stopped ? t.exited : t.running}</span>
            <code className="muted small">{active.sid}</code>
            <span className="grow" />
            <button onClick={restart} disabled={busy}>{t.restart}</button>
            <button onClick={close} disabled={busy} title={t.endHint}>{t.end}</button>
          </div>
          {error && <div className="error">{error}</div>}
          {!!meta?.prompts.length && (
            <div className="prompts">
              {meta.prompts.map((p) => (
                <button key={p} className="chip" disabled={stopped} onClick={() => sendRef.current?.(p + "\r")} title={t.sendHint}>
                  {p}
                </button>
              ))}
            </div>
          )}
          <TerminalPanel
            key={`${active.sid}-${termKey}`}
            sid={active.sid}
            stopped={stopped}
            exitText={t.exitText}
            onReady={(send) => (sendRef.current = send)}
            onExit={() => setExited(true)}
          />
          <Files sid={active.sid} tick={events.length} />
        </section>
        <section className="run-right">
          {!!meta?.observe.length && (
            <details className="observe" open>
              <summary>{t.observe}</summary>
              <ul>{meta.observe.map((o) => <li key={o}>{o}</li>)}</ul>
            </details>
          )}
          <Inspector events={events} chapter={version} />
        </section>
      </div>
    );
  }

  return (
    <div className="lcc-root">
      {user && (
        <div className="userbar muted small">
          {user} · <button className="link" onClick={logout}>{t.logout}</button>
        </div>
      )}
      {body}
    </div>
  );
}
