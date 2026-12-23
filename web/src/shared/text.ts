// The little Markdown that answers use. Everything becomes text nodes: nothing
// that a customer, a document or a model wrote is ever treated as HTML.

export type Piece =
  | { kind: "text"; text: string }
  | { kind: "bold"; text: string }
  | { kind: "cite"; number: number };

export function pieces(line: string): Piece[] {
  const found: Piece[] = [];
  let end = 0;
  for (const match of line.matchAll(/\*\*(.+?)\*\*|\s?\[(\d{1,2})\]/g)) {
    if (match.index > end) found.push({ kind: "text", text: line.slice(end, match.index) });
    found.push(
      match[1] !== undefined
        ? { kind: "bold", text: match[1] }
        : { kind: "cite", number: Number(match[2]) },
    );
    end = match.index + match[0].length;
  }
  if (end < line.length) found.push({ kind: "text", text: line.slice(end) });
  return found;
}

export type Block = { kind: "line" | "item"; pieces: Piece[] };

export function blocks(text: string): Block[] {
  return text
    .split("\n")
    .filter((line) => line.trim())
    .map((line) => {
      const item = /^\s*(?:[-*•]|\d+\.)\s+(.*)$/.exec(line);
      return item
        ? { kind: "item", pieces: pieces(item[1] ?? "") }
        : { kind: "line", pieces: pieces(line) };
    });
}
