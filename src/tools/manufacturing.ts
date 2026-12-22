import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";

type Call = (name: string, args: Record<string, unknown>) => Promise<unknown>;

function respond(result: unknown) {
  return { content: [{ type: "text" as const, text: JSON.stringify(result, null, 2) }] };
}

export function registerManufacturingTools(server: McpServer, callKicadScript: Function) {
  const call = callKicadScript as Call;

  server.tool(
    "export_fab_bundle",
    "Generate a fabrication/assembly output bundle into outputDir with kicad-cli: Gerbers (X2 default), " +
      "Gerber drill files (plus drill map when the installed CLI supports it), CSV position file (mm, both " +
      "sides), optional BOM CSV from schematicPath, and optional top/bottom assembly drawings (3D renders, " +
      "SVG fallback). Writes fab_notes.txt and manifest.json with per-file sizes/SHA-256 and can also create " +
      "fab_bundle.zip. Refuses a non-empty outputDir unless force=true. Never uploads anything; review before " +
      "ordering. Fails if any requested step fails; optional steps are labelled.",
    {
      boardPath: z.string(),
      outputDir: z.string(),
      schematicPath: z.string().optional().describe("Schematic used for the BOM when includeBom is true"),
      includeAssemblyDrawings: z.boolean().optional().describe("Default true"),
      includeBom: z.boolean().optional().describe("Default true (needs schematicPath)"),
      zip: z.boolean().optional().describe("Default true: also write fab_bundle.zip inside outputDir"),
      force: z.boolean().optional().describe("Allow writing into a non-empty directory; default refuses"),
    },
    async (args) => respond(await call("export_fab_bundle", args)),
  );

  server.tool(
    "verify_fab_package",
    "Read-only verification of a fabrication package directory: classifies Gerbers/drill/position files, " +
      "checks required classes (copper/edge/drill = errors, mask/silk/position = warnings), Gerber/Excellon " +
      "header sanity, manifest.json existence and SHA-256 integrity, and (with boardPath) copper-layer count, " +
      "position-file reference comparison and whether the board or schematic changed after the export. Verdict " +
      "PASS / REVIEW / FAIL / INCOMPLETE — never PASS when a requested comparison could not run. Never writes " +
      "to packageDir.",
    {
      packageDir: z.string(),
      boardPath: z
        .string()
        .optional()
        .describe(
          "Source board: compares layers, placed parts, and whether it changed after the export",
        ),
      schematicPath: z
        .string()
        .optional()
        .describe("Source schematic: reports whether it changed after the export"),
    },
    async (args) => respond(await call("verify_fab_package", args)),
  );

  server.tool(
    "export_assembly_drawings",
    "Export per-side assembly/fabrication drawings (SVG or PDF) into outputDir with kicad-cli, using " +
      "silkscreen, mask, fab, courtyard and Edge.Cuts layers. Bottom side is mirrored and handled by KiCad. " +
      "Refuses a non-empty outputDir unless force=true. Visual assembly aid from the board, not a BOM-driven " +
      "drawing with CPL callouts.",
    {
      boardPath: z.string(),
      outputDir: z.string(),
      sides: z.array(z.enum(["top", "bottom"])).optional().describe('Default ["top", "bottom"]'),
      format: z.enum(["svg", "pdf"]).optional().describe('Default "svg"'),
      force: z.boolean().optional().describe("Allow writing into a non-empty directory; default refuses"),
    },
    async (args) => respond(await call("export_assembly_drawings", args)),
  );
}
