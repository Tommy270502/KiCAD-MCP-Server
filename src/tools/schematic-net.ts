import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";

type Call = (name: string, args: Record<string, unknown>) => Promise<unknown>;

function respond(result: unknown) {
  return { content: [{ type: "text" as const, text: JSON.stringify(result, null, 2) }] };
}

const pointSchema = z.union([
  z.object({ x: z.number(), y: z.number() }),
  z.tuple([z.number(), z.number()]),
]);

export function registerSchematicNetTools(server: McpServer, callKicadScript: Function) {
  const call = callKicadScript as Call;

  server.tool(
    "add_bus",
    "Add a bus as one KiCad (bus ...) node per consecutive pair of points (KiCad stores wires/buses as " +
      "separate two-point nodes). Points are in mm; snap rounds them to gridMm (default 1.27) and duplicate " +
      "consecutive points are rejected. File-level edit only; connectivity/ERC is not verified.",
    {
      schematicPath: z.string(),
      points: z.array(pointSchema).min(2).describe("At least 2 points, each {x, y} or [x, y] in mm"),
      gridMm: z.number().positive().optional().describe("Default 1.27"),
      snap: z.boolean().optional().describe("Snap points to gridMm; default true"),
    },
    async (args) => respond(await call("add_bus", args)),
  );

  server.tool(
    "add_bus_entry",
    "Add a bus entry (at x y) (size sizeX sizeY) to a .kicad_sch file. Position is snapped to gridMm " +
      "(default 1.27) when snap is true; zero sizeX or sizeY is rejected.",
    {
      schematicPath: z.string(),
      x: z.number(),
      y: z.number(),
      sizeX: z.number().optional().describe("Default 2.54"),
      sizeY: z.number().optional().describe("Default 2.54"),
      snap: z.boolean().optional().describe("Default true"),
      gridMm: z.number().positive().optional().describe("Default 1.27"),
    },
    async (args) => respond(await call("add_bus_entry", args)),
  );

  server.tool(
    "delete_bus",
    "Delete exactly one bus segment whose stored endpoints match start/end in either order within " +
      "toleranceMm (default 0.5). On a miss the reply lists candidate bus segments touching the points.",
    {
      schematicPath: z.string(),
      start: z.object({ x: z.number(), y: z.number() }),
      end: z.object({ x: z.number(), y: z.number() }),
      toleranceMm: z.number().positive().optional().describe("Default 0.5"),
    },
    async (args) => respond(await call("delete_bus", args)),
  );

  server.tool(
    "list_buses",
    "List bus segments (start/end/lengthMm), bus entries (at/size), parsed bus_alias definitions, and " +
      "bus-vector-style labels (names containing '[' and ']'). Read-only file-level parse; connectivity " +
      "and ERC are not verified.",
    {
      schematicPath: z.string(),
    },
    async (args) => respond(await call("list_buses", args)),
  );

  server.tool(
    "add_junction",
    "Add a junction at (x, y) in a .kicad_sch file. Refuses with success=false when a junction already " +
      "exists within 0.01 mm of the requested position (file left unchanged).",
    {
      schematicPath: z.string(),
      x: z.number(),
      y: z.number(),
    },
    async (args) => respond(await call("add_junction", args)),
  );

  server.tool(
    "rename_schematic_net",
    "Rename the quoted name of matching top-level label/global_label/hierarchical_label nodes (S-expression " +
      "aware; other file content is preserved). Pin names, sheet pins, properties, netclass assignments and " +
      "bus aliases are not renamed. dryRun previews counts and positions without writing.",
    {
      schematicPath: z.string(),
      oldName: z.string(),
      newName: z.string(),
      labelTypes: z
        .array(z.enum(["label", "global_label", "hierarchical_label"]))
        .optional()
        .describe("Default all three"),
      dryRun: z.boolean().optional().describe("Preview only; default false"),
    },
    async (args) => respond(await call("rename_schematic_net", args)),
  );
}
