import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { afterEach, describe, expect, it, vi } from "vitest";
import { KiCADMcpServer } from "../src/server.js";

// The JLCPCB package tool, driven through the real server with only the Python
// worker stubbed.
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
  const client = new Client({ name: "package-test", version: "0.0.0" });
  await client.connect(clientSide);
  clients.push(client);
  return { client, backend };
}

describe("export_jlcpcb_package", () => {
  it("passes the name of the part number field on", async () => {
    const { client, backend } = await connect({ success: true, uploads: {}, issues: [] });
    const args = {
      boardPath: "/tmp/x.kicad_pcb",
      schematicPath: "/tmp/x.kicad_sch",
      outputDir: "/tmp/order",
      lcscField: "Order No",
    };
    await client.callTool({ name: "export_jlcpcb_package", arguments: args });
    expect(backend.mock.calls.at(-1)).toEqual(["export_jlcpcb_package", args]);
  });

  it("names the files to upload in its description", async () => {
    const { client } = await connect({});
    const { tools } = await client.listTools();
    const tool = tools.find((t) => t.name === "export_jlcpcb_package");
    for (const word of ["Gerber zip", "BOM", "CPL", "LCSC"]) {
      expect(tool?.description).toContain(word);
    }
  });
});
