/**
 * Board tools that say what belongs where instead of taking coordinates.
 */
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { boardReply } from "./board-text.js";

type CommandFunction = (command: string, params: Record<string, unknown>) => Promise<unknown>;

const point = z.union([z.array(z.number()).length(2), z.object({ x: z.number(), y: z.number() })]);
const boardPath = z
  .string()
  .optional()
  .describe("Absolute .kicad_pcb path (default: the loaded board)");

const rule = z.object({
  ref: z.string().optional().describe("Part to place, e.g. C3"),
  refs: z.array(z.string()).optional().describe("Several parts under one rule, in order"),
  near: z.string().optional().describe("Pin to sit next to, REF.PIN, e.g. U2.3 or U2.VIN"),
  maxDistance: z.number().optional().describe("With near: refuse a spot farther away (mm)"),
  edge: z.enum(["left", "right", "top", "bottom"]).optional().describe("Board edge, front outward"),
  along: z
    .union([z.literal("center"), z.number()])
    .optional()
    .describe("With edge: center, or mm from the edge's left or top end"),
  inset: z.number().optional().describe("With edge: mm inside the edge"),
  overhang: z.number().optional().describe("With edge: mm over the edge"),
  at: point.optional().describe("Exact place [x, y] in mm"),
  rotation: z.number().optional().describe("Degrees (default: the best one)"),
  side: z.enum(["front", "back"]).optional(),
});

export function registerBoardLayoutTools(server: McpServer, callKicadScript: CommandFunction) {
  server.tool(
    "place_parts",
    "Place board parts by relation: next to a pin, at an edge, or at a point. The best free spot and " +
      "rotation are found: no courtyard overlap, inside the outline, off keep-outs. Rules run in order, " +
      'later parts make way. Example: rules [{"ref":"J1","edge":"left"},{"ref":"C3","near":"U2.3",' +
      '"maxDistance":2}]. Saves. Reply: position and pad-to-pad distance per part, overlaps, parts not placed and why.',
    {
      boardPath,
      rules: z.array(rule).min(1).describe("Each rule: ref or refs, and one of near, edge, at"),
      fixed: z.array(z.string()).optional().describe("Parts that must not move"),
      dryRun: z.boolean().optional().describe("Only report, save nothing"),
    },
    async (args) => boardReply(await callKicadScript("place_parts", args)),
  );

  server.tool(
    "setup_board",
    "Set up a board in one call: outline, design rules of the fab, 45° corners, net classes, mounting " +
      'holes, ground pours. Example: {"size":[50,40],"mountingHoles":{"size":"M3","inset":3.5},"classes":' +
      '[{"name":"Power","nets":["+3V3","GND"],"trackWidth":0.5}],"groundPour":true}. Saves all or nothing. ' +
      "Reply: what the files hold now.",
    {
      boardPath,
      size: z
        .array(z.number())
        .length(2)
        .optional()
        .describe("[width, height] in mm; leave out to keep the outline"),
      cornerRadius: z.number().optional().describe("mm (default 0)"),
      origin: point.optional().describe("Top left corner (default: as before, else [100, 80])"),
      layers: z
        .union([z.literal(2), z.literal(4)])
        .optional()
        .describe("Copper layers"),
      fab: z
        .enum(["jlcpcb_2layer", "jlcpcb_4layer"])
        .optional()
        .describe("Default: by the number of layers"),
      mountingHoles: z
        .object({
          size: z.enum(["M2", "M2.5", "M3", "M4", "M5"]).optional().describe("Default M3"),
          inset: z.number().optional().describe("Centre to edge in mm (default 3.5)"),
        })
        .optional()
        .describe("One locked hole in each corner"),
      classes: z
        .array(
          z.object({
            name: z.string(),
            nets: z.array(z.string()).optional(),
            trackWidth: z.number().optional(),
            clearance: z.number().optional(),
            viaDiameter: z.number().optional(),
            viaDrill: z.number().optional(),
          }),
        )
        .optional()
        .describe("Net classes; lengths in mm"),
      groundPour: z.boolean().optional().describe("Ground zones on both outer layers"),
      dryRun: z.boolean().optional().describe("Only report, save nothing"),
    },
    async (args) => boardReply(await callKicadScript("setup_board", args)),
  );
}
