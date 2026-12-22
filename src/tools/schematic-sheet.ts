/**
 * Tools for what is written on a schematic sheet besides the circuit: notes and
 * headings, no-connect marks, and the title block. Python side:
 * schematic_texts.py, schematic_no_connects.py, schematic_title_block.py.
 */

import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { reply } from "./plain-reply.js";

type Reply = { success?: boolean; message?: string; [key: string]: unknown };
type Call = (name: string, args: Record<string, unknown>) => Promise<Reply>;

const schematicPath = z.string().describe("Path to the .kicad_sch sheet file");
const point = z.union([z.array(z.number()).length(2), z.object({ x: z.number(), y: z.number() })]);
const pinNumber = z.union([z.string(), z.number()]);

function respond(result: Reply) {
  const { success, message, ...rest } = result;
  if (success === false) {
    const text = message || "Unknown error";
    return { content: [{ type: "text" as const, text }], isError: true };
  }
  const detail = Object.fromEntries(Object.entries(rest).filter(([key]) => !key.startsWith("_")));
  const parts = [message, Object.keys(detail).length ? JSON.stringify(detail, null, 2) : ""];
  return { content: [{ type: "text" as const, text: parts.filter(Boolean).join("\n") }] };
}

export function registerSchematicSheetTools(server: McpServer, callKicadScript: Function) {
  const call = callKicadScript as Call;

  server.tool(
    "edit_schematic_text",
    "Change a note or heading that is already on a schematic sheet: its wording, position, angle, " +
      "size, weight or justification. Only the fields given change; the rest of the file keeps " +
      "every byte. Get the uuid from list_schematic_texts. Use this to keep notes in step when a " +
      "design value changes.",
    {
      schematicPath,
      uuid: z.string().describe("The text to change, from list_schematic_texts"),
      text: z.string().min(1).optional().describe("New wording; \\n starts a new line"),
      position: point.optional().describe("New anchor in mm, as [x, y] or {x, y}"),
      angle: z
        .union([z.literal(0), z.literal(90), z.literal(180), z.literal(270)])
        .optional()
        .describe("Rotation in degrees: 0, 90, 180 or 270"),
      fontSize: z.number().positive().optional().describe("Text size in mm"),
      bold: z.boolean().optional(),
      italic: z.boolean().optional(),
      justify: z
        .enum(["left", "center", "right"])
        .optional()
        .describe("Side of the anchor the text grows from"),
    },
    async (args) => respond(await call("edit_schematic_text", args)),
  );

  server.tool(
    "delete_schematic_text",
    "Delete a note or heading from a schematic sheet. Get the uuid from list_schematic_texts.",
    { schematicPath, uuid: z.string().describe("The text to delete, from list_schematic_texts") },
    async (args) => respond(await call("delete_schematic_text", args)),
  );

  server.tool(
    "list_no_connects",
    "List the no-connect marks (X) on a schematic sheet with the pin each one sits on, and name " +
      "the leftovers on no pin (ERC: no_connect_dangling), which clean_schematic deletes.",
    { schematicPath },
    async (args) => reply(await call("list_no_connects", args)),
  );

  const which = {
    uuid: z.string().optional().describe("The mark, from list_no_connects"),
    position: point.optional().describe("Or where the mark is, in mm: [x, y] or {x, y}"),
    componentRef: z.string().optional().describe("Or the part it is on, with pinNumber"),
    pinNumber: pinNumber.optional().describe("Pin number on componentRef"),
  };

  server.tool(
    "move_no_connect",
    "Move a no-connect mark (X) to another pin or position. Name the mark by uuid, position, or " +
      "componentRef + pinNumber, and the target by toComponentRef + toPinNumber (exact pin end) " +
      "or toPosition.",
    {
      schematicPath,
      ...which,
      toPosition: point.optional().describe("Target in mm, as [x, y] or {x, y}"),
      toComponentRef: z.string().optional().describe("Target part, with toPinNumber"),
      toPinNumber: pinNumber.optional().describe("Target pin number on toComponentRef"),
    },
    async (args) => respond(await call("move_no_connect", args)),
  );

  server.tool(
    "delete_no_connect",
    "Delete a no-connect mark (X), for example when its pin comes into use. Name it by uuid, " +
      "position, or componentRef + pinNumber.",
    { schematicPath, ...which },
    async (args) => respond(await call("delete_no_connect", args)),
  );

  server.tool(
    "get_schematic_title_block",
    "Read a schematic sheet's title block: title, date, revision, company and comments.",
    { schematicPath },
    async (args) => respond(await call("get_schematic_title_block", args)),
  );

  const field = (what: string) => z.string().optional().describe(`${what} ("" clears it)`);
  server.tool(
    "set_schematic_title_block",
    "Fill in a schematic sheet's title block. Only the fields given change. In a hierarchical " +
      "design each sheet file has its own title block.",
    {
      schematicPath,
      title: field("Title"),
      date: field("Date, normally YYYY-MM-DD"),
      revision: field("Revision"),
      company: field("Company"),
      comments: z
        .record(z.string().regex(/^[1-9]$/, "comments are numbered 1 to 9"), z.string())
        .optional()
        .describe('Comment lines by number, 1 to 9, as {"1": "first line"} ("" clears one)'),
    },
    async (args) => respond(await call("set_schematic_title_block", args)),
  );
}
