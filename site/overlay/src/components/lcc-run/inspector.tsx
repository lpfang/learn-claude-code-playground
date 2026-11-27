"use client";

import { useMemo, useState } from "react";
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

function TokenChart({ calls, selected, onSelect }: { calls: LlmCall[]; selected?: number; onSelect: (seq: number) => void }) {
  if (calls.length === 0) return null;
  const vals = calls.map((c) => c.usage?.input_tokens || 0);
  const max = Math.max(...vals, 1);
  return (
    <div className="chart">
      <div className="token-bars" role="list" aria-label="每次模型调用的输入 token 数">
        {calls.map((call, i) => {
          const value = call.usage?.input_tokens;
          return (
            <button type="button" className="token-bar-item" key={call.seq} aria-pressed={selected === call.seq} aria-label={`选择第 ${i + 1} 次调用`} onClick={() => onSelect(call.seq)}>
              <span className="token-bar-value">{value == null ? "未知" : value.toLocaleString()}</span>
              <div className="token-bar-track">
                <div className="token-bar" style={{ height: `${((value ?? 0) / max) * 100}%` }} />
              </div>
              <span className="muted small">第 {i + 1} 次</span>
            </button>
          );
        })}
      </div>
      <div className="muted small">输入 tokens · 峰值 {max.toLocaleString()}</div>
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

function TurnCard({ t }: { t: Turn }) {
  const [showJson, setShowJson] = useState(false);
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
        <span className="grow" />
        <button
          type="button"
          className="small"
          aria-pressed={showJson}
          aria-label={`第 ${t.index + 1} 次调用的 JSON`}
          onClick={() => setShowJson((shown) => !shown)}
        >
          {showJson ? "返回" : "json"}
        </button>
      </div>
      {showJson ? (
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
  const calls = useMemo(() => events.filter(isCall), [events]);
  const turns = useMemo(() => buildTurns(calls), [calls]);
  const totals = useMemo(
    () => calls.reduce((a, c) => ({ i: a.i + (c.usage?.input_tokens || 0), o: a.o + (c.usage?.output_tokens || 0) }), { i: 0, o: 0 }),
    [calls],
  );
  const [selectedSeq, setSelectedSeq] = useState<number | null>(null);
  const selected = turns.find((t) => t.call.seq === selectedSeq) ?? turns[0];
  const latest = calls[calls.length - 1];

  return (
    <div className="inspector">
      <div className="panel-title">
        🔍 检查器
        <span className="muted small">
          {calls.length} 次模型调用 · 累计 in {totals.i.toLocaleString()} / out {totals.o.toLocaleString()} tokens{latest ? ` · ${latest.model}` : ""}
        </span>
        <span className="grow" />
      </div>
      <TokenChart calls={calls} selected={selected?.call.seq} onSelect={setSelectedSeq} />
      {turns.length > 0 && (
        <div className="call-tabs" role="group" aria-label="选择模型调用">
          {turns.map((t) => (
            <button type="button" key={t.call.seq} aria-pressed={selected?.call.seq === t.call.seq} onClick={() => setSelectedSeq(t.call.seq)}>
              第 {t.index + 1} 次
            </button>
          ))}
        </div>
      )}
      {selected && <ContextPanel key={`context-${selected.call.seq}`} call={selected.call} />}
      <div className="inspector-body" key={`body-${selected?.call.seq ?? "empty"}`}>
        {selected && <TurnCard key={selected.call.seq} t={selected} />}
        {calls.length === 0 && <div className="muted pad">在左侧终端输入一个任务，模型调用会实时出现在这里。</div>}
      </div>
    </div>
  );
}
