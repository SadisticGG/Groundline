import { expect, test } from "vitest";
import { follow, newKey, type Refused } from "./follow";
import { blocks, pieces } from "./text";

test("bold, citations and markup from strangers", () => {
  expect(pieces("Costs **9.90 EUR** [2]. <b>x</b>")).toEqual([
    { kind: "text", text: "Costs " },
    { kind: "bold", text: "9.90 EUR" },
    { kind: "cite", number: 2 },
    { kind: "text", text: ". <b>x</b>" },
  ]);
  expect(blocks("Steps:\n\n1. Hold\n- Wait").map((b) => b.kind)).toEqual(["line", "item", "item"]);
});

const json = (body: object, status = 200) => new Response(JSON.stringify(body), { status });

test("follows versions, survives errors, stops without access", async () => {
  const answers = [
    json({ version: "a" }),
    new Response(null, { status: 204 }),
    json({ detail: "down" }, 502),
    new TypeError("offline"),
    json({ version: "b" }),
    json({ detail: "Sign in first." }, 401),
  ];
  const queries: string[] = [];
  const shown: string[] = [];
  const troubles: (number | null)[] = [];
  const pauses: number[] = [];
  await follow<{ version: string }>(
    async (query) => {
      queries.push(query);
      const next = answers.shift();
      if (next instanceof Response) return next;
      throw next;
    },
    (state) => shown.push(state.version),
    (error: Refused | null) => troubles.push(error && error.status),
    new AbortController().signal,
    async (ms) => void pauses.push(ms),
  );
  expect(shown).toEqual(["a", "b"]);
  expect(queries[0]).toBe("");
  expect(queries[1]).toBe("version=a&wait=25");
  expect(queries.at(-1)).toBe("version=b&wait=25");
  expect(troubles).toEqual([502, 0, null, 401]);
  expect(pauses).toEqual([1000, 2000]);
});

test("keys differ", () => {
  expect(newKey()).toMatch(/^[0-9a-f]{32}$/);
  expect(newKey()).not.toBe(newKey());
});
