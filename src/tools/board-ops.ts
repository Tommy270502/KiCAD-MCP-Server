import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";

type Call = (name: string, args: Record<string, unknown>) => Promise<unknown>;

function respond(result: unknown) {
  return { content: [{ type: "text" as const, text: JSON.stringify(result, null, 2) }] };
}

export function registerBoardOpsTools(server: McpServer, callKicadScript: Function) {
  const call = callKicadScript as Call;

  server.tool(
    "ripup_net",
    "Remove saved-board copper on a net: every top-level track segment on the net (optionally restricted " +
      "to listed layers) and, unless includeVias=false, every via on the net. Edits the saved .kicad_pcb " +
      "file directly with balanced-parenthesis scanning, preserving all other bytes; refuses when KiCad " +
      "lock files (*.lck) are present. dryRun=true reports what would be removed without writing. Unknown " +
      "nets fail. No DRC or zone refill is run afterwards.",
    {
      boardPath: z.string().describe("Path to the saved .kicad_pcb file"),
      net: z.string().describe("Net name from the board's net table"),
      includeVias: z.boolean().optional().describe("Also remove vias on the net; default true"),
      layers: z
        .array(z.string())
        .optional()
        .describe("Optional layer names; restricts which segments are removed (vias unaffected)"),
      dryRun: z.boolean().optional().describe("Default false: compute and report without writing"),
    },
    async (args) => respond(await call("ripup_net", args)),
  );

  server.tool(
    "resize_net_traces",
    "Rewrite the (width ...) value inside matching top-level segment nodes on a net (optionally restricted " +
      "to layers) in the saved .kicad_pcb file. Preserves all other bytes and formatting. Refuses widths " +
      "<= 0, non-finite values, or > 20 mm, unknown nets, and KiCad lock files (*.lck). dryRun=true reports " +
      "the change without writing. Does not touch vias, zones or the net table.",
    {
      boardPath: z.string().describe("Path to the saved .kicad_pcb file"),
      net: z.string().describe("Net name from the board's net table"),
      widthMm: z.number().describe("New trace width in mm (> 0, <= 20)"),
      layers: z
        .array(z.string())
        .optional()
        .describe("Optional layer names; restricts which segments are resized"),
      dryRun: z.boolean().optional().describe("Default false: compute and report without writing"),
    },
    async (args) => respond(await call("resize_net_traces", args)),
  );

  server.tool(
    "remove_zone",
    "Remove matching top-level (zone ...) nodes from the saved .kicad_pcb file. Requires an explicit " +
      "selector: index (0-based zone order), net, layer, or all=true; refuses with no selector. Validates " +
      "index range, refuses KiCad lock files (*.lck), preserves all other bytes, and supports dryRun. " +
      "Returns removed count and per-zone summaries (net, layer, bbox).",
    {
      boardPath: z.string().describe("Path to the saved .kicad_pcb file"),
      index: z.number().int().optional().describe("0-based zone index"),
      net: z.string().optional().describe("Match zones whose net name equals this"),
      layer: z.string().optional().describe("Match zones that include this layer"),
      all: z.boolean().optional().describe("Default false: select all zones"),
      dryRun: z.boolean().optional().describe("Default false: compute and report without writing"),
    },
    async (args) => respond(await call("remove_zone", args)),
  );

  server.tool(
    "route_polyline",
    "Insert straight top-level track segments between consecutive points on one layer and net in the " +
      "saved .kicad_pcb file. Points are {x, y} or [x, y] in mm (at least 2); consecutive duplicate points " +
      "are rejected, as are unknown nets (resolved to their numeric code via the board net table), widths " +
      "<= 0 or > 20 mm, and KiCad lock files (*.lck). Adds one (segment ...) node per pair with a fresh " +
      "UUID; adds no vias or layer changes and never alters the net table. dryRun=true reports without writing.",
    {
      boardPath: z.string().describe("Path to the saved .kicad_pcb file"),
      net: z.string().describe("Net name that must exist in the board net table"),
      layer: z.string().describe("Copper layer name, e.g. F.Cu or B.Cu"),
      widthMm: z.number().describe("Trace width in mm (> 0, <= 20)"),
      points: z
        .array(
          z.union([
            z.object({ x: z.number(), y: z.number() }),
            z.tuple([z.number(), z.number()]),
          ]),
        )
        .describe("Polyline points in mm, as {x, y} or [x, y]; at least 2, no zero-length steps"),
      dryRun: z.boolean().optional().describe("Default false: compute and report without writing"),
    },
    async (args) => respond(await call("route_polyline", args)),
  );

  server.tool(
    "board_inventory",
    "Read-only compact inventory of a saved .kicad_pcb file: Edge.Cuts outline bounding box (and area " +
      "when closed rect/polygon), footprint count and by-layer counts, segment count with total length per " +
      "layer and width histogram, via count with drill/size distributions, zone counts grouped by layer " +
      "and net, and nets with at least 2 pads (capped). File-based only: no DRC, no connectivity check; " +
      "pads/tracks/vias/zones are counted as stored in the saved file.",
    {
      boardPath: z.string().describe("Path to the saved .kicad_pcb file"),
    },
    async (args) => respond(await call("board_inventory", args)),
  );
}
