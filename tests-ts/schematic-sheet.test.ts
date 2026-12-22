import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { afterEach, describe, expect, it, vi } from "vitest";
import { KiCADMcpServer } from "../src/server.js";
import { allowedInMode } from "../src/tools/operating-mode.js";

// Notes, no-connect marks and the title block of a schematic sheet, driven
// through the real server with only the Python worker stubbed.
const SCRIPT = join(dirname(fileURLToPath(import.meta.url)), "..", "python", "kicad_interface.py");
const clients: Client[] = [];

afterEach(async () => {
  vi.restoreAllMocks();
  while (clients.length > 0) await clients.pop()!.close();
});

async function connect(reply: unknown) {
  const backend = vi
    .spyOn(
      KiCADMcpServer.prototype as unknown as { callKicadScript: () => Promise<unknown> },
      "callKicadScript",
    )
    .mockResolvedValue(reply);
  const kicad = new KiCADMcpServer(SCRIPT, "error");
  const mcp = (kicad as unknown as { server: McpServer }).server;
  const [clientSide, serverSide] = InMemoryTransport.createLinkedPair();
  await mcp.connect(serverSide);
  const client = new Client({ name: "sheet-test", version: "0.0.0" });
  await client.connect(clientSide);
  clients.push(client);
  return { client, backend };
}

const textOf = (result: unknown) => (result as { content: { text: string }[] }).content[0].text;
const sheet = { schematicPath: "/tmp/x.kicad_sch" };

describe("list_schematic_texts", () => {
  it("shows the uuid, which is what edit and delete need", async () => {
    const { client } = await connect({
      success: true,
      texts: [
        {
          text: "C3: fit 3.9 pF",
          position: { x: 78.74, y: 132.08 },
          angle: 0,
          font_size: 1.27,
          bold: false,
          italic: false,
          justify: "left",
          uuid: "67a59aba-0000",
        },
      ],
    });
    const result = await client.callTool({ name: "list_schematic_texts", arguments: sheet });
    expect(textOf(result)).toContain("67a59aba-0000");
    expect(textOf(result)).toContain("C3: fit 3.9 pF");
  });
});

describe("check_schematic_legibility", () => {
  it.each(["drawn by KiCad", "estimated (kicad-cli not found)"])(
    "says how the texts were measured: %s",
    async (textMeasured) => {
      const { client } = await connect({
        success: true,
        total: 1,
        counts: { "texts too close": 1 },
        problems: [
          {
            kind: "texts too close",
            items: "C3.Value / label:ANT_LB",
            box: { x0: 102.26, y0: 88.09, x1: 106.24, y1: 89.44 },
          },
        ],
        textMeasured,
      });
      const result = await client.callTool({
        name: "check_schematic_legibility",
        arguments: sheet,
      });
      expect(textOf(result)).toContain(textMeasured);
      expect(textOf(result)).toContain("C3.Value / label:ANT_LB");
    },
  );
});

describe("sheet editing tools reach the Python command with their arguments", () => {
  it.each([
    ["edit_schematic_text", { uuid: "u", text: "new", position: [1, 2], angle: 90, bold: true }],
    ["edit_schematic_text", { uuid: "u", position: { x: 1, y: 2 }, justify: "center" }],
    ["delete_schematic_text", { uuid: "u" }],
    ["list_no_connects", {}],
    ["delete_no_connect", { componentRef: "U1", pinNumber: 4 }],
    ["move_no_connect", { uuid: "u", toComponentRef: "U1", toPinNumber: "4" }],
    ["get_schematic_title_block", {}],
    ["set_schematic_title_block", { title: "Sensor board", comments: { "1": "first" } }],
  ])("%s %j", async (tool, args) => {
    const { client, backend } = await connect({ success: true, message: "done by the backend" });
    const result = await client.callTool({ name: tool, arguments: { ...sheet, ...args } });
    expect(result.isError ?? false).toBe(false);
    expect(textOf(result)).toContain("done by the backend");
    expect(backend).toHaveBeenCalledWith(tool, { ...sheet, ...args });
  });

  it.each([
    ["edit_schematic_text", { uuid: "u", angle: 45 }],
    ["edit_schematic_text", { text: "no uuid" }],
    ["set_schematic_title_block", { comments: { "12": "there are nine" } }],
  ])("%s refuses %j before it reaches the backend", async (tool, args) => {
    const { client, backend } = await connect({ success: true });
    const result = await client.callTool({ name: tool, arguments: { ...sheet, ...args } });
    expect(result.isError).toBe(true);
    expect(backend).not.toHaveBeenCalled();
  });

  it("a refusal from the backend is an error that carries its reason", async () => {
    const { client } = await connect({ success: false, message: "No text with uuid u" });
    const result = await client.callTool({
      name: "delete_schematic_text",
      arguments: { ...sheet, uuid: "u" },
    });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toContain("No text with uuid u");
  });
});

describe("read-only mode", () => {
  it.each(["list_no_connects", "get_schematic_title_block"])("allows %s", (tool) => {
    expect(allowedInMode(tool, "readonly")).toBe(true);
  });
  it.each([
    "edit_schematic_text",
    "delete_schematic_text",
    "move_no_connect",
    "delete_no_connect",
    "set_schematic_title_block",
  ])("refuses %s", (tool) => {
    expect(allowedInMode(tool, "readonly")).toBe(false);
  });
});
