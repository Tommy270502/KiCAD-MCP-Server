/**
 * Sourcing tools: JLCPCB parts for a whole schematic, and values that exist as
 * Basic parts. The Python side writes the reply as text; it is passed on as is.
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";

/** The text of a backend result; an error reply when the command failed. */
export function reply(result: any) {
  if (result?.success) {
    return { content: [{ type: "text" as const, text: String(result.text) }] };
  }
  const message = result?.message || result?.errorDetails || "unknown error";
  return { content: [{ type: "text" as const, text: `Error: ${message}` }], isError: true };
}

const numberOrText = z.union([z.number(), z.string()]);

export function registerSourcingTools(server: McpServer, callKicadScript: Function) {
  server.tool(
    "source_schematic_parts",
    `Choose a JLCPCB part for every part of a schematic, all sheets, in one call. Equal parts share one line. Rules: package fits the footprint, capacitor rating at least 1.5 x the rail (from net names; VBUS = 5 V), resistors 1 % or better, Basic before Extended. Numbers already there are kept unless sold out or unfit. Writes nothing unless apply is true.
Example: {"schematicPath": "/abs/demo.kicad_sch"}; then the same with "apply": true, and "overrides": {"L1": "C17701264"} for parts it could not decide.
Reply: totals (Basic, Extended, fees, cost per board), one line per BOM line with two alternatives, then the parts that need your decision with candidates.`,
    {
      schematicPath: z.string().describe("Absolute path of any .kicad_sch of the project"),
      references: z
        .array(z.string())
        .optional()
        .describe("Only these parts, e.g. ['C1', 'C2']; default all"),
      quantity: z.number().int().positive().optional().default(5).describe("Number of boards"),
      apply: z
        .boolean()
        .optional()
        .default(false)
        .describe("Write LCSC, MPN, Manufacturer and JLCPCB_Library, then read them back"),
      replaceExtended: z
        .boolean()
        .optional()
        .default(false)
        .describe("Replace Extended numbers by Basic or Preferred parts with equal or better data"),
      overrides: z
        .record(z.string(), z.string())
        .optional()
        .describe(
          "Your choice per part: a C-number ({'L1': 'C17701264'}), or a new value to draw and source ({'R5': '22k'})",
        ),
      constraints: z
        .record(z.string(), z.string())
        .optional()
        .describe("Needs per part, e.g. {'C3': '25V X5R', 'L1': '2A', 'R1': '0.1%'}"),
    },
    async (args: any) => reply(await callKicadScript("source_schematic_parts", args)),
  );

  server.tool(
    "find_standard_values",
    `Resistor pairs for a feedback divider, or the nearest single value, that exist as Basic parts. Read-only.
Examples: {"outputVoltage": 3.3, "referenceVoltage": 0.596} gives 100k over 22k = 3.305 V; {"value": "22.1k"}; {"value": "56pF", "package": "0603"}.
Reply: one line per pair or part with the result, the error and the LCSC numbers.`,
    {
      outputVoltage: numberOrText.optional().describe("Wanted output voltage"),
      referenceVoltage: numberOrText.optional().describe("Feedback reference voltage of the chip"),
      ratio: z.number().optional().describe("Instead of the voltages: Vout / Vref, above 1"),
      top: z.string().optional().describe("Fixed resistor from output to feedback, e.g. '100k'"),
      bottom: z.string().optional().describe("Fixed resistor from feedback to ground"),
      minTotal: z.string().optional().describe("Least top + bottom, default 10k"),
      maxTotal: z.string().optional().describe("Most top + bottom, default 1M"),
      value: z.string().optional().describe("A single value instead, e.g. '22.1k', '56pF 50V'"),
      package: z.string().optional().default("0402").describe("Chip size, default 0402"),
      limit: z.number().optional().describe("Number of results, default 5"),
    },
    async (args: any) => reply(await callKicadScript("find_standard_values", args)),
  );
}
