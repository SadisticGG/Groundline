// <script src="https://support.example/widget.js" defer
//   data-session="/support-session"   endpoint of your site that returns {"token": "..."} for a
//                                     signed-in customer and 204 for a visitor; optional
//   data-language="ru"                default: the language of the page
//   data-theme="auto"                 follow the visitor's dark mode; default: light
// ></script>
import { follow, newKey, refusal, type Refused } from "../shared/follow";
import { blocks, type Piece } from "../shared/text";
import { style } from "./style";
import { words, type Language } from "./words";

type Source = { number: number; kind: "document" | "tool"; title: string; heading: string; quote: string };
type Message = {
  id: number;
  role: "customer" | "assistant" | "operator";
  author: string | null;
  text: string;
  sources: Source[];
};
type Conversation = {
  version: string;
  state: "bot" | "waiting" | "human";
  operator: string | null;
  replying: boolean;
  messages: Message[];
};
type Unsent = { key: string; text: string; error: string | null };

const STORED = "groundline-visitor";
const SEEN = "groundline-seen"; // the id of the last message that was read

const script = document.currentScript as HTMLScriptElement;
const api = `${new URL(script.src).origin}/v1/widget`;
const wanted = script.dataset.language ?? document.documentElement.lang;
const language: Language = wanted.startsWith("ru") ? "ru" : "en";
const say = words[language];

function element<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  attributes: Record<string, string> = {},
  ...children: (Node | string)[]
): HTMLElementTagNameMap[K] {
  const made = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) made.setAttribute(name, value);
  made.append(...children);
  return made;
}

function icon(path: string): SVGSVGElement {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const line = document.createElementNS(svg.namespaceURI, "path");
  for (const [name, value] of Object.entries({
    d: path,
    fill: "none",
    stroke: "currentColor",
    "stroke-width": "2",
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
  }))
    line.setAttribute(name, value);
  svg.append(line);
  return svg;
}

function storage(action: (s: Storage) => string | null | void): string | null {
  try {
    return action(localStorage) ?? null; // blocked in some private modes
  } catch {
    return null;
  }
}

class Widget {
  private token: string | null = null;
  private visitor = true;
  private following: AbortController | null = null;
  private conversation: Conversation | null = null;
  private unsent: Unsent[] = [];
  private seen = Number(storage((s) => s.getItem(SEEN)) ?? 0);
  private opening: Promise<string> | null = null;

  private readonly host = element("div", { "data-theme": script.dataset.theme ?? "light" });
  private readonly unread = element("span", { class: "unread", hidden: "" });
  private readonly launch = element(
    "button",
    { class: "launch", type: "button", "aria-label": say.open },
    icon("M4 5h16v11H11l-5 4v-4H4z"),
    this.unread,
  );
  private readonly state = element("div", { class: "state" });
  private readonly closing = element(
    "button",
    { class: "icon", type: "button", "aria-label": say.close },
    icon("M6 6l12 12M18 6L6 18"),
  );
  private readonly log = element("div", { class: "log", role: "log", "aria-live": "polite", tabindex: "0" });
  private readonly notice = element("div", { class: "notice", role: "status", hidden: "" });
  private readonly input = element("textarea", {
    rows: "1",
    maxlength: "2000",
    placeholder: say.placeholder,
    "aria-label": say.placeholder,
  });
  private readonly form = element(
    "form",
    {},
    this.input,
    element("button", { class: "send", "aria-label": say.send }, icon("M5 12h14M13 6l6 6-6 6")),
  );
  private readonly person = element("button", { class: "person", type: "button" }, say.person);
  private readonly panel = element(
    "section",
    { class: "panel", role: "dialog", "aria-label": say.title, hidden: "" },
    element("header", {}, element("div", {}, element("h2", {}, say.title), this.state), this.closing),
    this.log,
    this.notice,
    this.form,
    this.person,
  );

  async start(): Promise<void> {
    const root = this.host.attachShadow({ mode: "open" });
    const sheet = new CSSStyleSheet(); // allowed even where a policy forbids inline styles
    sheet.replaceSync(style);
    root.adoptedStyleSheets = [sheet];
    root.append(this.launch, this.panel);
    document.body.append(this.host);

    this.launch.addEventListener("click", () => this.toggle(true));
    this.closing.addEventListener("click", () => this.toggle(false));
    this.panel.addEventListener("keydown", (e) => {
      if (e.key === "Escape") this.toggle(false);
    });
    this.input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        this.form.requestSubmit();
      }
    });
    this.form.addEventListener("submit", (e) => {
      e.preventDefault();
      const text = this.input.value.trim();
      if (!text) return;
      this.input.value = "";
      this.send({ key: newKey(), text, error: null });
    });
    this.person.addEventListener("click", () => void this.callPerson());
    document.addEventListener("visibilitychange", () => this.listen());
    this.draw();

    await this.identify();
    this.listen();
  }

  /** The site knows its customers; anybody else is a visitor of this browser. */
  private async identify(): Promise<void> {
    const session = script.dataset.session;
    if (session) {
      try {
        const response = await fetch(session, { method: "POST" });
        if (response.status === 200) {
          this.token = ((await response.json()) as { token: string }).token;
          this.visitor = false;
          return;
        }
      } catch {
        // The chat still works without the site's help.
      }
    }
    this.token = storage((s) => s.getItem(STORED));
  }

  private toggle(open: boolean): void {
    this.panel.hidden = !open;
    this.launch.hidden = open;
    if (open) this.input.focus();
    else this.launch.focus();
    this.draw();
  }

  private listen(): void {
    if (document.hidden || !this.token) {
      this.following?.abort();
      this.following = null;
      return;
    }
    if (this.following) return;
    const { token } = this;
    const mine = new AbortController();
    this.following = mine;
    void follow<Conversation>(
      (query, signal) =>
        fetch(`${api}/conversation?${query}`, { signal, headers: { Authorization: `Bearer ${token}` } }),
      (state) => {
        this.conversation = state;
        this.unsent = this.unsent.filter((u) => u.error !== null || !this.arrived.has(u.key));
        this.draw();
      },
      (error) => this.trouble(error),
      mine.signal,
    ).then(() => {
      if (this.following === mine) this.following = null;
    });
  }

  private readonly arrived = new Set<string>();

  private trouble(error: Refused | null): void {
    if (error?.status === 401 && this.visitor) {
      storage((s) => s.removeItem(STORED)); // the conversation is gone: begin a new one
      this.token = null;
      this.conversation = null;
      this.draw();
      return;
    }
    this.tell(error ? say.offline : null);
  }

  private tell(text: string | null): void {
    this.notice.hidden = text === null;
    this.notice.textContent = text;
  }

  /** A visitor's conversation begins with the first message, not with a page view. */
  private async access(): Promise<string> {
    if (this.token) return this.token;
    this.opening ??= (async () => {
      const response = await fetch(`${api}/conversations`, { method: "POST" });
      if (!response.ok) throw await refusal(response);
      const { token } = (await response.json()) as { token: string };
      this.token = token;
      storage((s) => s.setItem(STORED, token));
      return token;
    })().finally(() => (this.opening = null));
    return this.opening;
  }

  private async post(path: string, body: object): Promise<void> {
    const token = await this.access();
    const response = await fetch(`${api}/${path}`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!response.ok) throw await refusal(response);
  }

  private async send(message: Unsent): Promise<void> {
    message.error = null;
    if (!this.unsent.includes(message)) this.unsent.push(message);
    this.draw(true);
    try {
      await this.post("messages", { text: message.text, key: message.key });
      this.arrived.add(message.key);
    } catch (error) {
      const { status } = error as Refused;
      message.error = status === 429 ? say.busy : status === 503 ? say.full : say.failed;
      this.draw();
    }
    this.listen();
  }

  private async callPerson(): Promise<void> {
    this.person.disabled = true;
    try {
      await this.post("person", { language });
      this.listen();
    } catch {
      this.tell(say.offline);
    } finally {
      this.person.disabled = false;
    }
  }

  private draw(toEnd = false): void {
    const now = this.conversation;
    const open = !this.panel.hidden;
    const messages = now?.messages ?? [];
    const last = messages.at(-1)?.id ?? 0;
    if (open && last > this.seen) {
      this.seen = last;
      storage((s) => s.setItem(SEEN, String(last)));
    }
    const unread = messages.filter((m) => m.id > this.seen && m.role !== "customer").length;
    this.unread.hidden = unread === 0;
    this.unread.textContent = String(unread);
    this.launch.setAttribute("aria-label", unread ? `${say.open} (${unread})` : say.open);
    this.state.textContent =
      now?.state === "human" ? say.with(now.operator ?? "") : now?.state === "waiting" ? say.waiting : say.bot;
    this.person.hidden = now !== null && now.state !== "bot";
    if (!open) return;

    const atEnd = this.log.scrollHeight - this.log.scrollTop - this.log.clientHeight < 60;
    const shown: Node[] = messages.map((m) => this.message(m));
    if (!messages.length) shown.unshift(element("p", { class: "hello" }, say.hello));
    shown.push(...this.unsent.map((u) => this.unsentMessage(u)));
    if (now?.replying) {
      const dots = [element("i"), element("i"), element("i")];
      shown.push(element("div", { class: "typing", role: "img", "aria-label": say.typing }, ...dots));
    }
    this.log.replaceChildren(...shown);
    if (atEnd || toEnd) this.log.scrollTop = this.log.scrollHeight;
  }

  private message(m: Message): HTMLElement {
    const made = element("div", { class: `message ${m.role}` });
    if (m.role === "operator") made.append(element("div", { class: "who" }, m.author ?? ""));
    made.append(this.bubble(m.text, m.role !== "customer"));
    if (m.sources.length) {
      const list = m.sources.map((s) => {
        if (s.kind === "tool") return element("li", { value: String(s.number) }, say.order);
        const title = element("b", {}, s.heading ? `${s.title} › ${s.heading}` : s.title);
        return element("li", { value: String(s.number) }, title, element("div", { class: "quote" }, s.quote));
      });
      made.append(element("details", {}, element("summary", {}, say.sources), element("ol", {}, ...list)));
    }
    return made;
  }

  private unsentMessage(u: Unsent): HTMLElement {
    const made = element("div", { class: "message customer unsent" }, this.bubble(u.text, false));
    if (u.error) {
      const retry = element("button", { type: "button" }, say.retry);
      retry.addEventListener("click", () => void this.send(u));
      made.append(element("div", { class: "failed" }, `${u.error} `, retry));
    }
    return made;
  }

  private bubble(text: string, formatted: boolean): HTMLElement {
    const bubble = element("div", { class: "bubble" });
    if (!formatted) {
      bubble.append(...text.split("\n").map((line) => element("p", {}, line)));
      return bubble;
    }
    let list: HTMLUListElement | null = null;
    for (const block of blocks(text)) {
      const inside = block.pieces.map((p) => this.piece(p));
      if (block.kind === "item") {
        if (!list) bubble.append((list = element("ul")));
        list.append(element("li", {}, ...inside));
      } else {
        list = null;
        bubble.append(element("p", {}, ...inside));
      }
    }
    return bubble;
  }

  private piece(p: Piece): Node | string {
    if (p.kind === "text") return p.text;
    return p.kind === "bold" ? element("b", {}, p.text) : element("sup", {}, String(p.number));
  }
}

const widget = new Widget();
if (document.body) void widget.start();
else document.addEventListener("DOMContentLoaded", () => void widget.start());
