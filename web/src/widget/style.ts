export const style = `
:host {
  all: initial;
  --accent: var(--groundline-accent, #1d5c4d);
  --on-accent: #fff;
  --surface: #fff; --soft: #eef2f0; --ink: #1a211f; --ink-2: #5b6763; --line: #dbe2df; --bad: #a83232;
  font: 15px/1.45 system-ui, "Segoe UI", Roboto, sans-serif;
  color: var(--ink);
}
@media (prefers-color-scheme: dark) {
  :host([data-theme="auto"]) {
    --accent: var(--groundline-accent, #2f8a73);
    --surface: #17201d; --soft: #24302c; --ink: #e8eeeb; --ink-2: #a0aeaa; --line: #33413c; --bad: #f09a9a;
  }
}
* { box-sizing: border-box; }
button { font: inherit; color: inherit; background: none; border: 0; padding: 0; cursor: pointer; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.launch, .panel { position: fixed; right: 20px; bottom: 20px; z-index: 2147483000; }
.launch { width: 56px; height: 56px; border-radius: 18px; background: var(--accent); color: var(--on-accent);
  display: grid; place-items: center; box-shadow: 0 6px 20px rgb(0 0 0 / .22); transition: transform .15s ease-out; }
.launch:active { transform: scale(.96); }
.launch svg { width: 26px; height: 26px; }
.unread { position: absolute; top: -4px; right: -4px; min-width: 20px; height: 20px; padding: 0 5px; border-radius: 10px;
  background: #c7432f; color: #fff; font-size: 12px; line-height: 20px; text-align: center; }
.panel { width: 380px; height: min(620px, calc(100dvh - 40px)); display: flex; flex-direction: column; overflow: hidden;
  background: var(--surface); border-radius: 16px; box-shadow: 0 12px 48px rgb(0 0 0 / .26);
  transform-origin: bottom right; animation: in .18s ease-out; }
@keyframes in { from { opacity: 0; transform: translateY(8px) scale(.98); } }
[hidden] { display: none !important; }
header { display: flex; align-items: center; gap: 12px; padding: 14px 12px 14px 18px; background: var(--accent); color: var(--on-accent); }
header div { flex: 1; min-width: 0; }
h2 { margin: 0; font-size: 16px; font-weight: 600; }
.state { font-size: 13px; opacity: .88; }
.icon { width: 36px; height: 36px; border-radius: 10px; display: grid; place-items: center; }
.icon:hover { background: rgb(255 255 255 / .14); }
.icon svg { width: 20px; height: 20px; }
header :focus-visible { outline-color: #fff; }
.log { flex: 1; overflow-y: auto; overscroll-behavior: contain; padding: 16px; display: flex; flex-direction: column; gap: 14px; }
.log > :first-child { margin-top: auto; }
.hello { color: var(--ink-2); }
.message { max-width: 88%; align-self: flex-start; overflow-wrap: anywhere; }
.message p, .message ul { margin: 0; } .message p + p, .message ul + p, .message p + ul { margin-top: 6px; }
.message ul { padding-left: 18px; }
.who { font-size: 12.5px; color: var(--ink-2); margin-bottom: 3px; }
.bubble { background: var(--soft); border-radius: 4px 14px 14px 14px; padding: 9px 13px; }
.customer { align-self: flex-end; }
.customer .bubble { background: var(--accent); color: var(--on-accent); border-radius: 14px 14px 4px 14px; }
.operator .bubble { background: none; border: 1px solid var(--accent); }
.unsent .bubble { opacity: .65; }
.failed { font-size: 13px; color: var(--bad); text-align: right; margin-top: 4px; }
.failed button { text-decoration: underline; }
sup { font-size: 11px; margin-left: 2px; color: var(--ink-2); }
details { font-size: 13px; margin-top: 6px; color: var(--ink-2); }
summary { cursor: pointer; width: fit-content; }
details li { margin-top: 6px; } details ol { margin: 0; padding-left: 20px; }
details b { font-weight: 600; color: var(--ink); }
.quote { display: -webkit-box; -webkit-line-clamp: 4; -webkit-box-orient: vertical; overflow: hidden; }
.typing { display: flex; gap: 5px; padding: 6px 2px; }
.typing i { width: 7px; height: 7px; border-radius: 50%; background: var(--ink-2); animation: blink 1.2s infinite both; }
.typing i:nth-child(2) { animation-delay: .15s; } .typing i:nth-child(3) { animation-delay: .3s; }
@keyframes blink { 0%, 70%, 100% { opacity: .25; } 35% { opacity: 1; } }
.notice { padding: 8px 16px; font-size: 13px; color: var(--bad); border-top: 1px solid var(--line); }
form { display: flex; align-items: flex-end; gap: 8px; padding: 10px; border-top: 1px solid var(--line); }
textarea { flex: 1; min-height: 40px; max-height: 120px; resize: none; field-sizing: content; font: inherit; font-size: 16px; color: inherit;
  background: var(--soft); border: 1px solid transparent; border-radius: 12px; padding: 8px 12px; }
textarea::placeholder { color: var(--ink-2); }
.send { width: 40px; height: 40px; border-radius: 12px; background: var(--accent); color: var(--on-accent); display: grid; place-items: center; flex: none; }
.send svg { width: 20px; height: 20px; }
.person { align-self: center; margin: 0 0 12px; font-size: 13px; color: var(--ink-2); text-decoration: underline; text-underline-offset: 3px; }
@media (max-width: 480px) { .panel { inset: 0; width: auto; height: auto; border-radius: 0; } }
@media (prefers-reduced-motion: reduce) { * { animation: none !important; transition: none !important; } }
`;
