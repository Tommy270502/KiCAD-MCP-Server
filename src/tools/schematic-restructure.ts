/**
 * Tools that restructure a hierarchical schematic: move parts between sheets,
 * edit sheet blocks and their pins, clear leftovers.
 */
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { reply } from "./plain-reply.js";

const schematicPath = z.string().describe("Absolute path of the .kicad_sch");

export function registerSchematicRestructureTools(server: McpServer, callKicadScript: Function) {
  server.tool(
    "clean_schematic",
    'Remove leftovers of earlier edits: no-connect marks on no pin, wires and labels connected to nothing, unconnected power symbols, duplicate or zero-length wires, duplicate junctions. Checks the whole project unless scope is "sheet". Never changes the netlist. The reply lists each removed item with sheet and position.',
    {
      schematicPath,
      scope: z
        .enum(["project", "sheet"])
        .optional()
        .describe("project (default): every sheet of the design; sheet: only this file"),
      dryRun: z.boolean().optional().describe("Only report"),
    },
    async (args: any) => reply(await callKicadScript("clean_schematic", args)),
  );

  const point = z.union([
    z.array(z.number()).length(2),
    z.object({ x: z.number(), y: z.number() }),
  ]);

  server.tool(
    "edit_sheet",
    "Move, resize or rename a sheet block on its parent sheet, or point it to another file. Pins and attached wires follow and everything lands on the 1.27 mm grid. With only sheetName it repairs a block that is off the grid (ERC endpoint_off_grid). The netlist is checked; if a wire cannot follow, nothing changes. The reply gives the final frame and pin positions.",
    {
      schematicPath: z.string().describe("Absolute path of the PARENT .kicad_sch"),
      sheetName: z.string().describe("Name of the block, e.g. Power"),
      position: point.optional().describe("New top left corner in mm, [x, y]"),
      size: z
        .union([z.array(z.number()).length(2), z.object({ width: z.number(), height: z.number() })])
        .optional()
        .describe("New [width, height] in mm"),
      newName: z.string().min(1).optional(),
      newFile: z.string().optional().describe("Existing .kicad_sch to use instead"),
    },
    async (args: any) => reply(await callKicadScript("edit_sheet", args)),
  );

  server.tool(
    "sync_sheet_pins",
    'Make the pins on a sheet block match the hierarchical labels inside the sheet: adds missing pins (inputs left, others right), corrects pin types, removes unwired pins without a label, enlarges the block when needed. Wired pins without a label are only reported. Example: sheetName "Power", side {"EN": "left"}.',
    {
      schematicPath: z.string().describe("Absolute path of the PARENT .kicad_sch"),
      sheetName: z.string().optional().describe("One block; default: all blocks on this sheet"),
      side: z
        .record(z.string(), z.enum(["left", "right", "top", "bottom"]))
        .optional()
        .describe("Edge for new pins, by pin name"),
      dryRun: z.boolean().optional().describe("Only report"),
    },
    async (args: any) => reply(await callKicadScript("sync_sheet_pins", args)),
  );
}
