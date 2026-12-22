/**
 * Connect schematic pins by name instead of by coordinates.
 * Python side: schematic_autowire.py. Its replies are finished text.
 */

import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";

type Reply = { success?: boolean; message?: string };
type Call = (name: string, args: Record<string, unknown>) => Promise<Reply>;

const schematicPath = z.string().describe("Absolute path of the .kicad_sch sheet");
const pins = z
  .array(z.string())
  .min(1)
  .describe('"REF.PIN", PIN is a number or name; a name on several pins means all of them');

function respond(result: Reply) {
  const content = [{ type: "text" as const, text: result.message || "Unknown error" }];
  return result.success === false ? { content, isError: true } : { content };
}

export function registerSchematicAutowireTools(server: McpServer, callKicadScript: Function) {
  const call = callKicadScript as Call;

  server.tool(
    "wire_nets",
    "Draw the wires of one or more nets: say which pins belong together, the server finds the " +
      "way and checks the result against KiCad's netlist (on a mismatch the file stays as it " +
      'was). Example: nets=[{"pins":["U1.12","J2.3"],"name":"SDA"},{"pins":["C3.2","U1.GND"],' +
      '"name":"GND"}]. A supply or ground name draws a rail or drops with power symbols, another ' +
      "name one label. Give all nets in one call. The reply says per net what was drawn, or why " +
      "it was refused.",
    {
      schematicPath,
      nets: z
        .array(
          z.object({
            pins,
            name: z.string().optional().describe("Net name; needed to join a named net"),
            style: z
              .enum(["auto", "wire", "label", "power"])
              .optional()
              .describe(
                "auto (default): wires, labels only where no clean way exists; wire: never label " +
                  "pairs; label: stub and label on each pin; power: power symbol on each pin",
              ),
          }),
        )
        .min(1),
      dryRun: z.boolean().optional().describe("Plan and check on a copy, write nothing"),
    },
    async (args) => respond(await call("wire_nets", args)),
  );

  server.tool(
    "check_nets",
    "Compare intended nets with KiCad's netlist of the whole project, by pins, not by names. " +
      'Example: expected=[{"pins":["U1.12","J2.3"],"name":"SDA"}]. The reply counts the nets ' +
      "that are right and lists only the differences: missing, foreign, joined, split. Without " +
      "expected: the netlist, one line per net, and the unconnected pins per part.",
    {
      schematicPath,
      expected: z
        .array(z.object({ pins, name: z.string().optional() }))
        .optional()
        .describe("The nets as they should be"),
      strict: z.boolean().optional().describe("Also list nets that nobody expected"),
    },
    async (args) => respond(await call("check_nets", args)),
  );

  server.tool(
    "unwire_nets",
    "Remove drawn connections by net or pin. nets: all wires, labels, junctions and power " +
      "symbols of these nets on this sheet. pins: only the wire from the pin to the next " +
      'junction, pin or label. Example: nets=["FB"] or pins=["R5.1"]. Other nets stay the same, ' +
      "checked with KiCad's netlist. The reply says what was removed and which pins are open.",
    {
      schematicPath,
      nets: z.array(z.string()).optional().describe("Net names on this sheet"),
      pins: pins.optional(),
      dryRun: z.boolean().optional().describe("Check on a copy, write nothing"),
    },
    async (args) => respond(await call("unwire_nets", args)),
  );
}
