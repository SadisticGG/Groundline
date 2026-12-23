import { useLayoutEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { newKey, Refused } from "../shared/follow";
import { blocks, type Piece } from "../shared/text";
import { change, type Action, type Message, type Thread } from "./api";
import { Time, useLive, useShared } from "./app";
import { field } from "./words";

export function Conversation({ id }: { id: string }) {
  const { say, me, signedOut } = useShared();
  const { value: thread, trouble } = useLive<Thread>(`/conversations/${id}`, signedOut);
  const [error, setError] = useState<string | null>(null);
  const log = useRef<HTMLDivElement>(null);
  const atEnd = useRef(true);
  const count = thread?.messages.length;

  useLayoutEffect(() => {
    if (log.current && atEnd.current) log.current.scrollTop = log.current.scrollHeight;
  }, [count, thread?.conversation.replying]);

  /** Run a change and show why it was refused. */
  async function attempt(action: () => Promise<unknown>): Promise<boolean> {
    try {
      await action();
      setError(null);
      return true;
    } catch (e) {
      if (e instanceof Refused && e.status === 401) signedOut();
      setError(e instanceof Refused && e.status ? e.message : say.offline);
      return false;
    }
  }

  if (!thread) return <main className="nothing">{trouble?.status === 404 ? say.gone : ""}</main>;
  const { conversation: c, messages, actions } = thread;
  const mine = c.operator_id === me.id;
  const holder =
    c.state === "human" ? (mine ? say.holder.mine : say.holder.other(c.operator ?? "")) : say.holder[c.state];
  const announced = new Set(messages.map((m) => m.action_id));

  return (
    <main className="conversation">
      <header>
        <a className="back" href="#/">
          {say.back}
        </a>
        <h2>{c.customer_id ?? say.visitor}</h2>
        <span className="channel">{say.channel[c.channel]}</span>
      </header>
      <div className={`holder ${mine ? "mine" : c.state}`}>
        <p role="status">{holder}</p>
        {c.state !== "human" && (
          <button
            className="primary"
            onClick={() => void attempt(() => change(`/conversations/${id}/take`))}
          >
            {say.take}
          </button>
        )}
        {mine && (
          <button onClick={() => void attempt(() => change(`/conversations/${id}/give-back`))}>
            {say.giveBack}
          </button>
        )}
      </div>
      <div
        className="log"
        ref={log}
        role="log"
        tabIndex={0}
        onScroll={(e) => {
          const box = e.currentTarget;
          atEnd.current = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
        }}
      >
        {messages.map((m, i) => {
          // The card belongs to the first message about the action.
          const first = messages.findIndex((other) => other.action_id === m.action_id) === i;
          const action = m.action_id && first && actions.find((a) => a.id === m.action_id);
          return (
            <div key={m.id} className="entry">
              <Bubble message={m} />
              {action && <ActionCard action={action} attempt={attempt} />}
            </div>
          );
        })}
        {actions
          .filter((a) => !announced.has(a.id))
          .map((a) => (
            <ActionCard key={a.id} action={a} attempt={attempt} />
          ))}
        {c.replying && <p className="writing">{say.writing}</p>}
      </div>
      {error && (
        <p className="error bar" role="alert">
          {error}
        </p>
      )}
      <Compose id={id} allowed={mine} attempt={attempt} />
    </main>
  );
}

type Attempt = (action: () => Promise<unknown>) => Promise<boolean>;

function Bubble({ message: m }: { message: Message }) {
  const { say } = useShared();
  const author = m.role === "operator" ? m.author : m.role === "assistant" ? say.assistant : null;
  return (
    <article className={`message ${m.role}`}>
      <p className="who">
        {author && <span>{author}</span>} <Time at={m.created_at} />
      </p>
      <div className="text">
        {m.role === "customer"
          ? m.text.split("\n").map((line, i) => <p key={i}>{line}</p>)
          : blocks(m.text).map((b, i) => (
              <p key={i} className={b.kind}>
                {b.pieces.map((p, j) => (
                  <Part key={j} piece={p} />
                ))}
              </p>
            ))}
      </div>
      {m.citations.length > 0 && (
        <details>
          <summary>{say.sources}</summary>
          <ol>
            {m.citations.map((s) => (
              <li key={s.number} value={s.number}>
                <b>{s.kind === "tool" ? say.tool : s.heading ? `${s.title} › ${s.heading}` : s.title}</b>
                <blockquote>{s.quote}</blockquote>
              </li>
            ))}
          </ol>
        </details>
      )}
    </article>
  );
}

function Part({ piece }: { piece: Piece }) {
  if (piece.kind === "bold") return <b>{piece.text}</b>;
  return piece.kind === "cite" ? <sup>{piece.number}</sup> : piece.text;
}

function shown(value: unknown): string {
  if (Array.isArray(value)) return value.map(shown).join(", ");
  return value !== null && typeof value === "object" ? JSON.stringify(value) : String(value);
}

function Facts({ title, facts }: { title: string; facts: Record<string, unknown> }) {
  const { say } = useShared();
  return (
    <section>
      <h4>{title}</h4>
      <dl>
        {Object.entries(facts)
          .filter(([, value]) => value !== null && value !== "")
          .map(([name, value]) => (
            <div key={name}>
              <dt>{field(say, name)}</dt>
              <dd>{shown(value)}</dd>
            </div>
          ))}
      </dl>
    </section>
  );
}

function ActionCard({ action: a, attempt }: { action: Action; attempt: Attempt }) {
  const { say, me } = useShared();
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const run = async (path: string, body: object) => {
    setBusy(true);
    await attempt(() => change(`/actions/${a.id}/${path}`, body));
    setBusy(false);
  };
  const open = a.status === "pending" || a.status === "failed";
  return (
    <article className={`action ${a.status}`}>
      <header>
        <h3>{say.toolName[a.tool] ?? field(say, a.tool)}</h3>
        <strong>{say.status[a.status]}</strong>
      </header>
      <div className="facts">
        <Facts title={say.request} facts={a.arguments} />
        {a.preview && <Facts title={say.record} facts={a.preview} />}
      </div>
      {a.error && <p className="error">{a.error}</p>}
      {open && me.role !== "approver" && <p className="hint">{say.onlyApprover}</p>}
      {a.status === "pending" && me.role === "approver" && (
        <div className="decision">
          <input
            value={note}
            maxLength={1000}
            placeholder={say.note}
            aria-label={say.note}
            onChange={(e) => setNote(e.target.value)}
          />
          <button disabled={busy} onClick={() => void run("decision", { approve: false, note })}>
            {say.reject}
          </button>
          <button
            className="primary"
            disabled={busy}
            onClick={() => void run("decision", { approve: true, note })}
          >
            {say.approve}
          </button>
        </div>
      )}
      {a.status === "failed" && me.role === "approver" && (
        <div className="decision">
          <button disabled={busy} onClick={() => void run("retry", {})}>
            {say.retry}
          </button>
        </div>
      )}
      <details>
        <summary>{say.history}</summary>
        <ol className="history">
          {a.events.map((e, i) => {
            const person = e.actor.startsWith("operator:") ? e.actor.slice(9) : null;
            const who = person ?? (e.actor === "assistant" ? say.assistant : say.system);
            const why = e.detail["note"];
            return (
              <li key={i}>
                <Time at={e.at} /> {who}: {say.event[e.event] ?? e.event}
                {typeof why === "string" && why ? ` (${why})` : ""}
              </li>
            );
          })}
        </ol>
      </details>
    </article>
  );
}

function Compose(props: { id: string; allowed: boolean; attempt: Attempt }) {
  const { say } = useShared();
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const key = useRef(newKey()); // the same until sent, so that a second try is no second message

  async function send(e?: FormEvent) {
    e?.preventDefault();
    if (!text.trim() || busy) return;
    setBusy(true);
    const body = { text, key: key.current };
    if (await props.attempt(() => change(`/conversations/${props.id}/messages`, body))) {
      setText("");
      key.current = newKey();
    }
    setBusy(false);
  }

  if (!props.allowed) return <p className="compose closed">{say.takeFirst}</p>;
  return (
    <form className="compose" onSubmit={(e) => void send(e)}>
      <textarea
        value={text}
        rows={2}
        maxLength={2000}
        placeholder={say.message}
        aria-label={say.message}
        autoFocus
        onChange={(e) => {
          setText(e.target.value);
          key.current = newKey();
        }}
        onKeyDown={(e: KeyboardEvent) => {
          if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
            e.preventDefault();
            void send();
          }
        }}
      />
      <button className="primary" disabled={busy || !text.trim()}>
        {say.send}
      </button>
    </form>
  );
}
