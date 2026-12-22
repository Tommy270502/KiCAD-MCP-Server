/**
 * Circuit tools: an electrical check of the whole design, and ready-wired circuit blocks.
 *
 * The Python side writes the reply as plain lines in `report`; it is passed on as it is.
 */
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";

type Call = (
  name: string,
  args: Record<string, unknown>,
) => Promise<{ success?: boolean; message?: string; errorDetails?: string; report?: string }>;

const point = z.union([z.object({ x: z.number(), y: z.number() }), z.array(z.number()).length(2)]);

export function registerCircuitTools(server: McpServer, callKicadScript: Function) {
  const call = callKicadScript as Call;

  const run = async (name: string, args: Record<string, unknown>) => {
    const result = await call(name, args);
    if (result.success !== true) {
      const text = [result.message ?? "Unknown error", result.errorDetails]
        .filter(Boolean)
        .join("\n");
      return { content: [{ type: "text" as const, text: `Failed: ${text}` }], isError: true };
    }
    return { content: [{ type: "text" as const, text: result.report ?? result.message ?? "ok" }] };
  };

  server.tool(
    "lint_circuit",
    "Finds electrical mistakes ERC does not see, in the whole project the sheet belongs to: supply " +
      "pin fed only through a capacitor, feedback pin on ground, wrong divider, missing decoupling, " +
      "bootstrap, reset or USB-C CC parts, no I2C pull-ups, joined supplies, stray no-connect marks " +
      'and more. Read-only. Example: {"schematicPath": "/p/a.kicad_sch", "vref": {"U2": 0.596}, ' +
      '"ignore": ["usb_esd:J1"]}. First line: counts; then one line per finding with rule, pins, ' +
      "sheet, what is wrong and the fix.",
    {
      schematicPath: z.string().describe("Absolute path of any sheet of the project"),
      vref: z
        .record(z.number())
        .optional()
        .describe("Reference voltage of a regulator from its datasheet, by reference"),
      ignore: z
        .array(z.string())
        .optional()
        .describe('Findings to hide: "rule:REF", or "rule" for all of them'),
    },
    async (args) => run("lint_circuit", args),
  );

  server.tool(
    "list_blocks",
    "Lists the ready-made circuit blocks for place_block: purpose, nets (ports), values with " +
      "defaults and formulas, size. Pass block for one of them only.",
    { block: z.string().optional() },
    async (args) => run("list_blocks", args),
  );

  server.tool(
    "place_block",
    "Draws one ready-made sub-circuit with parts, wires, power symbols, labels and heading, and " +
      "checks it with KiCad's netlist and ERC; if a check fails the sheet stays unchanged. See " +
      'list_blocks for the names. Example: {"schematicPath": "/p/a.kicad_sch", "block": "divider", ' +
      '"at": [50.8, 25.4], "nets": {"top": "+5V", "out": "VSENSE"}, "values": {"r1": "100k"}}. ' +
      "The reply names the parts, the ports with coordinates, the area used and the values to take " +
      "from the datasheet.",
    {
      schematicPath: z.string().describe("Absolute path of the .kicad_sch to draw on"),
      block: z.string().describe("Block name from list_blocks"),
      at: point
        .optional()
        .describe("Top left corner of the block in mm; left out: the first free place"),
      nets: z
        .record(z.union([z.string(), z.array(z.string())]))
        .optional()
        .describe("Net name for each port"),
      values: z
        .record(z.union([z.string(), z.number(), z.boolean(), z.array(z.string())]))
        .optional()
        .describe("Part values and options"),
      refs: z
        .record(z.string())
        .optional()
        .describe('References by role, e.g. {"r1": "R7"}; left out: the next free ones'),
      dryRun: z.boolean().optional().describe("Do all checks, write nothing"),
    },
    async (args) => run("place_block", args),
  );
}
