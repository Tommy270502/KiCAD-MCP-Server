import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";

type Call = (name: string, args: Record<string, unknown>) => Promise<unknown>;

function respond(result: unknown) {
  return { content: [{ type: "text" as const, text: JSON.stringify(result, null, 2) }] };
}

export function registerRemediateTools(server: McpServer, callKicadScript: Function) {
  const call = callKicadScript as Call;

  server.tool(
    "add_fiducials",
    "Saved-board DRC remediation helper: embed fiducial footprints (default Fiducial_1mm_Mask2mm from the " +
      "installed KiCad library) into the .kicad_pcb. Omit positions to place three fiducials 3 mm inset from " +
      "the Edge.Cuts bbox corners. Refuses when KiCad lock files are present; dryRun previews without writing. " +
      "Additive: existing FID refs get the next FID numbers.",
    {
      boardPath: z.string(),
      positions: z
        .array(z.object({ x: z.number(), y: z.number() }))
        .optional()
        .describe("Explicit fiducial positions in mm; omit for three inset board corners"),
      footprint: z.string().optional().describe("Footprint name or Lib:Name; default Fiducial_1mm_Mask2mm"),
      layer: z.string().optional().describe("Footprint layer; default F.Cu"),
      dryRun: z.boolean().optional().describe("Default false: report what would be added without writing"),
    },
    async (args) => respond(await call("add_fiducials", args)),
  );

  server.tool(
    "mirror_back_side_text",
    "Saved-board DRC remediation helper: add 'mirror' to effects/justify of back-layer text (top-level " +
      "gr_text and footprint fp_text/property on B.Cu, B.SilkS, B.Mask or B.Fab) that lacks it, so KiCad's " +
      "nonmirrored_text_on_back_layer DRC warning clears. Front-side text untouched; dryRun previews without " +
      "writing. Re-run DRC to confirm; visual-only change.",
    {
      boardPath: z.string(),
      dryRun: z.boolean().optional().describe("Default false: report what would change without writing"),
    },
    async (args) => respond(await call("mirror_back_side_text", args)),
  );

  server.tool(
    "auto_place_footprint_texts",
    "Saved-board silkscreen remediation helper: move Reference/Value silk text anchors that sit on a pad to " +
      "the first clear candidate above/below/left/right of the footprint pad/courtyard bbox. Heuristic — " +
      "unrotated and rotated footprints are transformed; cases without a clear candidate are listed in " +
      "unresolved, not guessed. dryRun previews without writing; DRC stays authoritative.",
    {
      boardPath: z.string(),
      clearanceMm: z.number().nonnegative().optional().describe("Pad clearance in mm; default 0.25"),
      dryRun: z.boolean().optional().describe("Default false: report what would move without writing"),
    },
    async (args) => respond(await call("auto_place_footprint_texts", args)),
  );
}
