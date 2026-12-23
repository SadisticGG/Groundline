import { createContext, use, useCallback, useEffect, useState, type FormEvent } from "react";
import { follow, Refused } from "../shared/follow";
import { change, get, type Inbox, type Operator, type Summary } from "./api";
import { Conversation } from "./conversation";
import { words, type Language, type Words } from "./words";

type Shared = { say: Words; language: Language; me: Operator; signedOut: () => void };
const Context = createContext<Shared | null>(null);

export function useShared(): Shared {
  const shared = use(Context);
  if (!shared) throw new Error("outside of the console");
  return shared;
}

function preferred(): Language {
  const stored = localStorage.getItem("groundline-language");
  return (stored ?? navigator.language).startsWith("ru") ? "ru" : "en";
}

/** The newest state of `path`, kept up to date while the component is shown. */
export function useLive<T extends { version: string }>(path: string, signedOut: () => void) {
  const [state, setState] = useState<{ path: string; value: T } | null>(null);
  const [trouble, setTrouble] = useState<Refused | null>(null);
  useEffect(() => {
    const stop = new AbortController();
    setTrouble(null);
    void follow<T>(
      (query, signal) => get(`${path}?${query}`, signal),
      (value) => setState({ path, value }),
      (error) => {
        setTrouble(error);
        if (error?.status === 401) signedOut();
      },
      stop.signal,
    );
    return () => stop.abort();
  }, [path, signedOut]);
  return { value: state?.path === path ? state.value : null, trouble };
}

export function App() {
  const [language, setLanguage] = useState(preferred);
  const [me, setMe] = useState<Operator | null | undefined>(undefined);
  const signedOut = useCallback(() => setMe(null), []);
  const say = words[language];

  useEffect(() => {
    get("/session")
      .then(async (r) => setMe(r.ok ? ((await r.json()) as Operator) : null))
      .catch(() => setMe(null));
  }, []);
  useEffect(() => {
    document.documentElement.lang = language;
  }, [language]);

  const switchLanguage = () => {
    const next = language === "ru" ? "en" : "ru";
    localStorage.setItem("groundline-language", next);
    setLanguage(next);
  };
  if (me === undefined) return null;
  if (me === null) return <SignIn say={say} signedIn={setMe} switchLanguage={switchLanguage} />;
  return (
    <Context value={{ say, language, me, signedOut }}>
      <Console switchLanguage={switchLanguage} />
    </Context>
  );
}

function SignIn(props: {
  say: Words;
  signedIn: (me: Operator) => void;
  switchLanguage: () => void;
}) {
  const { say } = props;
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    setBusy(true);
    try {
      const response = await change("/session", {
        login: form.get("login"),
        password: form.get("password"),
      });
      props.signedIn((await response.json()) as Operator);
    } catch (e) {
      const status = e instanceof Refused ? e.status : 0;
      setError(status === 401 ? say.wrong : status === 429 ? say.tooMany : say.offline);
      setBusy(false);
    }
  }

  return (
    <main className="sign-in">
      <form onSubmit={submit}>
        <h1>Groundline</h1>
        <label>
          {say.login}
          <input name="login" autoComplete="username" autoCapitalize="none" required autoFocus />
        </label>
        <label>
          {say.password}
          <input name="password" type="password" autoComplete="current-password" required />
        </label>
        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}
        <button className="primary" disabled={busy}>
          {say.signIn}
        </button>
      </form>
      <button className="quiet" onClick={props.switchLanguage}>
        {say.other}
      </button>
    </main>
  );
}

function useSelected(): string | null {
  const read = () => /^#\/([0-9a-f-]{36})$/.exec(location.hash)?.[1] ?? null;
  const [selected, setSelected] = useState(read);
  useEffect(() => {
    const changed = () => setSelected(read());
    addEventListener("hashchange", changed);
    return () => removeEventListener("hashchange", changed);
  }, []);
  return selected;
}

const GROUPS = ["waiting", "decide", "human", "bot"] as const;

function group(c: Summary): (typeof GROUPS)[number] {
  return c.state !== "waiting" && c.pending_actions > 0 ? "decide" : c.state;
}

function Console({ switchLanguage }: { switchLanguage: () => void }) {
  const { say, me, signedOut } = useShared();
  const selected = useSelected();
  const { value: inbox, trouble } = useLive<Inbox>("/conversations", signedOut);
  const all = inbox?.conversations ?? [];
  const calls = all.filter((c) => c.state === "waiting" || c.pending_actions > 0).length;

  useEffect(() => {
    document.title = calls ? `(${calls}) Groundline` : "Groundline";
  }, [calls]);

  return (
    <div className={selected ? "console reading" : "console"}>
      <nav className="inbox" aria-label="Groundline">
        <header>
          <h1>Groundline</h1>
          <button className="quiet" onClick={switchLanguage}>
            {say.other}
          </button>
        </header>
        <div className="list">
          {inbox && !all.length && <p className="empty">{say.nobody}</p>}
          {GROUPS.map((state) => {
            const some = all.filter((c) => group(c) === state);
            if (!some.length) return null;
            return (
              <section key={state} className={state}>
                <h2>
                  {say.groups[state]} <span>{some.length}</span>
                </h2>
                <ul>
                  {some.map((c) => (
                    <Row key={c.id} summary={c} selected={c.id === selected} />
                  ))}
                </ul>
              </section>
            );
          })}
        </div>
        <footer>
          <span>{me.name}</span>
          <button
            className="quiet"
            onClick={() => void change("/session", {}, "DELETE").finally(signedOut)}
          >
            {say.signOut}
          </button>
        </footer>
      </nav>
      {selected ? (
        <Conversation key={selected} id={selected} />
      ) : (
        <main className="nothing">{say.choose}</main>
      )}
      {trouble && trouble.status !== 401 && (
        <p className="offline" role="status">
          {say.offline}
        </p>
      )}
    </div>
  );
}

function Row({ summary: c, selected }: { summary: Summary; selected: boolean }) {
  const { say, me } = useShared();
  const who = { customer: "", assistant: `${say.assistant}: `, operator: `${c.operator ?? ""}: ` };
  return (
    <li>
      <a href={`#/${c.id}`} aria-current={selected ? "page" : undefined}>
        <span className="name">{c.customer_id ?? say.visitor}</span>
        <Time at={c.last_at} />
        <span className="last">
          {c.last_role === "operator" && !c.operator ? "" : who[c.last_role]}
          {c.last_text.replaceAll("**", "")}
        </span>
        <span className="facts">
          <span>{say.channel[c.channel]}</span>
          {c.operator && <span>{c.operator_id === me.id ? say.you : c.operator}</span>}
          {c.pending_actions > 0 && c.state === "waiting" && <strong>{say.decide}</strong>}
        </span>
      </a>
    </li>
  );
}

export function Time({ at }: { at: string }) {
  const { language } = useShared();
  const date = new Date(at);
  const today = date.toDateString() === new Date().toDateString();
  const short = today
    ? date.toLocaleTimeString(language, { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleDateString(language, { day: "numeric", month: "short" });
  return (
    <time dateTime={at} title={date.toLocaleString(language)}>
      {short}
    </time>
  );
}
