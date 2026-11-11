"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import type { Block, GatewayEvent, LlmCall, Message, Tool } from "./api";

const isCall = (e: GatewayEvent): e is LlmCall => e.type === "llm_call";

function systemText(system: unknown): string {
  if (typeof system === "string") return system;
  if (Array.isArray(system)) return system.map((b) => (b as Block).text ?? JSON.stringify(b)).join("\n\n");
  return system == null ? "" : JSON.stringify(system, null, 2);
}

function asBlocks(content: Message["content"]): Block[] {
  return typeof content === "string" ? [{ type: "text", text: content }] : content;
}

function short(v: unknown, n = 600): string {
  const s = typeof v === "string" ? v : JSON.stringify(v, null, 2);
  return s.length > n ? s.slice(0, n) + `\n… (${s.length - n} 字符已省略)` : s;
}

function toolResultText(content: unknown): string {
  if (typeof content === "string") return content;
  if (Array.isArray(content)) return content.map((b) => (b as Block).text ?? JSON.stringify(b)).join("\n");
  return JSON.stringify(content);
}

function BlockView({ b, role }: { b: Block; role: string }) {
  const [full, setFull] = useState(false);
  if (b.type === "text") {
    return (
      <div className={`blk text ${role}`}>
        <span className="tag">{role === "assistant" ? "assistant · text" : "user · text"}</span>
        <div className="body">{b.text}</div>
      </div>
    );
  }
  if (b.type === "thinking" || b.type === "redacted_thinking") {
    const text = String(b.thinking ?? "(redacted)");
    return (
      <details className="blk thinking">
        <summary>
          <span className="tag">assistant · {b.type}</span> <span className="muted small">模型的思考过程（{text.length} 字符），点击展开</span>
        </summary>
        <div className="body">{text}</div>
      </details>
    );
  }
  if (b.type === "tool_use") {
    return (
      <div className="blk tool-use">
        <span className="tag">assistant · tool_use</span>
        <div className="tool-name">🔧 {b.name}</div>
        <pre>{short(b.input, full ? 1e9 : 800)}</pre>
        {JSON.stringify(b.input).length > 800 && <button className="link small" onClick={() => setFull(!full)}>{full ? "收起" : "展开全部"}</button>}
      </div>
    );
  }
  if (b.type === "tool_result") {
    const text = toolResultText(b.content);
    return (
      <div className={"blk tool-result" + (b.is_error ? " err" : "")}>
        <span className="tag">user · tool_result{b.is_error ? " · is_error" : ""}</span>
        <pre>{full ? text : short(text, 800)}</pre>
        {text.length > 800 && <button className="link small" onClick={() => setFull(!full)}>{full ? "收起" : "展开全部"}</button>}
      </div>
    );
  }
  return (
    <div className="blk other">
      <span className="tag">{role} · {b.type}</span>
      <pre>{short(b)}</pre>
    </div>
  );
}

interface Turn {
  call: LlmCall;
  index: number;
  added: Message[]; // messages the harness appended since the previous call
  rewritten: boolean; // history was shortened/rewritten (e.g. compaction)
  toolsChanged: boolean;
  systemChanged: boolean;
}

function buildTurns(calls: LlmCall[]): Turn[] {
  const turns: Turn[] = [];
  let prev: LlmCall | null = null;
  calls.forEach((call, index) => {
    const msgs = call.request.messages || [];
    let added = msgs;
    let rewritten = false;
    if (prev) {
      const expected = (prev.request.messages?.length || 0) + 1; // + previous assistant reply
      const prefixSame =
        msgs.length >= expected &&
        JSON.stringify(msgs[0]) === JSON.stringify(prev.request.messages?.[0]);
      if (prefixSame) added = msgs.slice(expected);
      else rewritten = true;
    }
    const toolNames = (c: LlmCall | null) => (c?.request.tools || []).map((t) => t.name).join(",");
    turns.push({
      call,
      index,
      added,
      rewritten,
      toolsChanged: !!prev && toolNames(prev) !== toolNames(call),
      systemChanged: !!prev && systemText(prev.request.system) !== systemText(call.request.system),
    });
    prev = call;
  });
  return turns;
}

function TokenChart({ calls }: { calls: LlmCall[] }) {
  if (calls.length === 0) return null;
  const vals = calls.map((c) => c.usage?.input_tokens || 0);
  const max = Math.max(...vals, 1);
  const w = 100 / calls.length;
  return (
    <div className="chart" title="每次调用的 input tokens（≈ 当时上下文大小）">
      <svg viewBox="0 0 100 30" preserveAspectRatio="none">
        {vals.map((v, i) => (
          <rect key={i} x={i * w + w * 0.1} width={w * 0.8} y={30 - (v / max) * 28} height={(v / max) * 28} />
        ))}
      </svg>
      <div className="muted small">input tokens 每轮变化 · 峰值 {max.toLocaleString()}</div>
    </div>
  );
}

function ContextPanel({ call }: { call: LlmCall }) {
  const tools: Tool[] = call.request.tools || [];
  return (
    <details className="ctx">
      <summary>
        system prompt + {tools.length} 个工具 <span className="muted small">（每次调用都会完整发送）</span>
      </summary>
      <h5>system</h5>
      <pre>{systemText(call.request.system) || "（无）"}</pre>
      <h5>tools</h5>
      {tools.map((t) => (
        <details key={t.name} className="tool-def">
          <summary>
            <code>{t.name}</code> <span className="muted small">{t.description?.slice(0, 80)}</span>
          </summary>
          <pre>{JSON.stringify(t.input_schema, null, 2)}</pre>
        </details>
      ))}
    </details>
  );
}

function TurnCard({ t, raw }: { t: Turn; raw: boolean }) {
  const { call } = t;
  const resp = call.response;
  return (
    <div className="turn">
      <div className="turn-head">
        <strong>第 {t.index + 1} 次调用</strong>
        <span className="muted small">
          messages={call.request.messages.length} · in {call.usage?.input_tokens ?? "?"} / out {call.usage?.output_tokens ?? "?"} tokens · {(call.latency_ms / 1000).toFixed(1)}s
        </span>
        {call.status !== 200 && <span className="badge err">HTTP {call.status}</span>}
        {t.toolsChanged && <span className="badge info">工具列表变了</span>}
        {t.systemChanged && <span className="badge info">system 变了</span>}
        {t.rewritten && <span className="badge warn">历史被重写（压缩？）</span>}
      </div>
      {raw ? (
        <pre className="raw">{JSON.stringify(call, null, 2)}</pre>
      ) : (
        <>
          <div className="section-label">→ harness 发给模型的新内容{t.rewritten ? "（完整 messages）" : ""}</div>
          {t.added.length === 0 && <div className="muted small pad-s">（无新增）</div>}
          {t.added.map((m, i) => asBlocks(m.content).map((b, j) => <BlockView key={`${i}-${j}`} b={b} role={m.role} />))}
          <div className="section-label">← 模型返回{resp?.stop_reason ? ` · stop_reason=${resp.stop_reason}` : ""}</div>
          {resp?.content?.map((b, i) => <BlockView key={i} b={b} role="assistant" />)}
          {call.error != null && <pre className="blk err">{short(call.error)}</pre>}
          {resp?.stop_reason === "end_turn" && <div className="loop-end">循环结束：没有 tool_use，agent_loop 返回</div>}
          {resp?.stop_reason === "tool_use" && <div className="loop-cont">↻ 有 tool_use → harness 执行工具，结果作为 tool_result 追加，再次调用模型</div>}
        </>
      )}
    </div>
  );
}

export function Inspector({ events }: { events: GatewayEvent[] }) {
  const [raw, setRaw] = useState(false);
  const [follow, setFollow] = useState(true);
  const bodyRef = useRef<HTMLDivElement>(null);
  const calls = useMemo(() => events.filter(isCall), [events]);
  const turns = useMemo(() => buildTurns(calls), [calls]);
  const totals = useMemo(
    () => calls.reduce((a, c) => ({ i: a.i + (c.usage?.input_tokens || 0), o: a.o + (c.usage?.output_tokens || 0) }), { i: 0, o: 0 }),
    [calls],
  );
  const latest = calls[calls.length - 1];

  useEffect(() => {
    if (follow && bodyRef.current) bodyRef.current.scrollTop = bodyRef.current.scrollHeight;
  }, [turns.length, follow]);

  // interleave lifecycle markers with turns, in seq order
  const items = events
    .filter((e) => e.type !== "llm_call")
    .map((e) => ({ seq: e.seq, node: <div key={`e${e.seq}`} className="marker">— {e.type === "run_start" ? "会话开始" : e.type === "run_restart" ? "进程重启" : e.type === "run_end" ? "会话结束" : e.type} —</div> }))
    .concat(turns.map((t) => ({ seq: t.call.seq, node: <TurnCard key={t.call.seq} t={t} raw={raw} /> })))
    .sort((a, b) => a.seq - b.seq);

  return (
    <div className="inspector">
      <div className="panel-title">
        🔍 检查器
        <span className="muted small">
          {calls.length} 次模型调用 · 累计 in {totals.i.toLocaleString()} / out {totals.o.toLocaleString()} tokens{latest ? ` · ${latest.model}` : ""}
        </span>
        <span className="grow" />
        <label className="small"><input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} /> 跟随</label>
        <label className="small"><input type="checkbox" checked={raw} onChange={(e) => setRaw(e.target.checked)} /> 原始 JSON</label>
      </div>
      <TokenChart calls={calls} />
      {latest && <ContextPanel call={latest} />}
      <div className="inspector-body" ref={bodyRef}>
        {items.map((x) => x.node)}
        {calls.length === 0 && <div className="muted pad">在左侧终端输入一个任务，模型调用会实时出现在这里。</div>}
      </div>
    </div>
  );
}
