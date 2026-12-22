/**
 * Backend answers as short text lines instead of JSON.
 *
 * Most handlers reply with `JSON.stringify(result, null, 2)`. The client wraps
 * every reply in JSON once more, so each quote and each newline with its indent
 * costs extra tokens. This wraps every registration once and rewrites such
 * replies: the message first, then one line per field, one line per list item.
 * Nothing is cut; only `success: true` and the internal fields are left out.
 *
 * Set KICAD_MCP_JSON_REPLIES=1 to keep the JSON, for scripts that parse it.
 */
import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";

export const JSON_REPLIES_ENV = "KICAD_MCP_JSON_REPLIES";

/** Replies that are meant to be handed on as JSON, to another tool or a program. */
const KEEP_JSON = new Set(["list_toolboxes", "get_pattern", "plan_pattern_instantiation"]);

/** How a call was carried out; it does not matter to the caller. */
const INTERNAL_FIELDS = new Set(["_backend", "_realtime"]);

type Fields = Record<string, unknown>;

const isObject = (v: unknown): v is Fields =>
  typeof v === "object" && v !== null && !Array.isArray(v);
const isScalar = (v: unknown) => typeof v !== "object" || v === null;

function scalar(value: unknown): string {
  // 12 digits drop float noise (50.800000000000004) and keep small values.
  if (typeof value === "number") return String(Number(value.toPrecision(12)));
  if (value === null || value === "") return "none";
  return String(value);
}

/** A value on one line. */
function inline(value: unknown): string {
  if (isScalar(value)) return scalar(value);
  if (Array.isArray(value)) return value.length ? `[${value.map(inline).join(", ")}]` : "none";
  const fields = value as Fields;
  const keys = Object.keys(fields);
  if (keys.length === 2 && typeof fields.x === "number" && typeof fields.y === "number")
    return `(${scalar(fields.x)}, ${scalar(fields.y)})`;
  return keys.length ? `{${pairs(fields)}}` : "none";
}

function pairs(fields: Fields): string {
  return Object.entries(fields)
    .map(([key, value]) => `${key}=${inline(value)}`)
    .join(", ");
}

function field(key: string, value: unknown): string[] {
  if (Array.isArray(value) && value.length > 0) {
    if (value.every(isScalar)) return [`${key}: ${value.map(scalar).join(", ")}`];
    return [
      `${key} (${value.length}):`,
      ...value.map((v) => `  ${isObject(v) ? pairs(v) : inline(v)}`),
    ];
  }
  if (isObject(value) && Object.values(value).some((v) => !isScalar(v)) && !("x" in value))
    return [`${key}:`, ...Object.entries(value).map(([k, v]) => `  ${k}: ${inline(v)}`)];
  return [`${key}: ${isObject(value) && !("x" in value) ? pairs(value) || "none" : inline(value)}`];
}

/** A backend answer as text; `skipMessage` when the message was already printed. */
export function compactText(result: unknown, skipMessage = false): string {
  if (Array.isArray(result))
    return result.length
      ? result.map((v) => (isObject(v) ? pairs(v) : inline(v))).join("\n")
      : "none";
  if (!isObject(result)) return scalar(result);
  const { success, message, ...rest } = result;
  const lines: string[] = [];
  if (success === false) lines.push(message ? `Failed: ${message}` : "Failed");
  else if (message && !skipMessage) lines.push(String(message));
  for (const [key, value] of Object.entries(rest))
    if (!INTERNAL_FIELDS.has(key)) lines.push(...field(key, value));
  return lines.join("\n") || "OK";
}

function parse(text: string): unknown {
  try {
    const value: unknown = JSON.parse(text);
    return isScalar(value) ? undefined : value;
  } catch {
    return undefined;
  }
}

/** Rewrites a text block that is JSON, or a message followed by JSON. */
export function compactBlock(text: string): string {
  if (/^\s*[{[]/.test(text)) {
    const whole = parse(text);
    return whole === undefined ? text : compactText(whole);
  }
  const start = text.search(/\n\{\s*("|\})/);
  if (start < 0) return text;
  const tail = parse(text.slice(start + 1));
  if (tail === undefined) return text;
  const head = text.slice(0, start).trimEnd();
  const said = isObject(tail) && typeof tail.message === "string" && head.includes(tail.message);
  return `${head}\n${compactText(tail, said)}`;
}

function compactReply(reply: any): any {
  if (!Array.isArray(reply?.content)) return reply;
  return {
    ...reply,
    content: reply.content.map((block: any) =>
      block?.type === "text" && typeof block.text === "string"
        ? { ...block, text: compactBlock(block.text) }
        : block,
    ),
  };
}

/**
 * Wraps `server.tool` and `server.registerTool`. Call before
 * `flagBackendFailuresAsErrors`, which has to see the JSON: the wrapper put on
 * first is the last to handle a reply.
 */
export function compactJsonReplies(server: McpServer): void {
  if (process.env[JSON_REPLIES_ENV] === "1") return;
  const target = server as unknown as Record<string, unknown>;
  for (const method of ["tool", "registerTool"]) {
    const original = target[method];
    if (typeof original !== "function") continue;
    target[method] = (...args: unknown[]) => {
      const last = args.length - 1;
      const handler = args[last];
      if (typeof handler === "function" && !KEEP_JSON.has(String(args[0])))
        args[last] = async (...callArgs: unknown[]) =>
          compactReply(await (handler as (...a: unknown[]) => unknown)(...callArgs));
      return (original as (...a: unknown[]) => unknown).apply(server, args);
    };
  }
}
