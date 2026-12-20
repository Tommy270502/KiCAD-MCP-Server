import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";

type Call = (name: string, args: Record<string, unknown>) => Promise<unknown>;

function respond(result: unknown) {
  return { content: [{ type: "text" as const, text: JSON.stringify(result, null, 2) }] };
}

export function registerLibcheckTools(server: McpServer, callKicadScript: Function) {
  const call = callKicadScript as Call;

  server.tool(
    "audit_stackup",
    "Read-only stackup audit of a saved .kicad_pcb: copper layers table, (setup (stackup ...)) rows " +
      "with thicknesses, board thickness from (general (thickness ...)), thickness diff and flags " +
      "(missing stackup = warning, copper count/name mismatch, thickness mismatch, invalid/missing " +
      "thickness, asymmetric buildup heuristic). Verdict ok / issues; no DFM or DRC claim.",
    { boardPath: z.string() },
    async (args) => respond(await call("audit_stackup", args)),
  );

  server.tool(
    "audit_library_tables",
    "Read-only library-table audit: project fp-lib-table/sym-lib-table plus global tables under " +
      "~/.config/kicad/*/, expands ${KICAD*_DIR}, ${KIPRJMOD} and ~, checks type 'KiCad' paths exist " +
      "and are non-empty (plugin/remote/Table entries reported not_checked), and lists footprint/" +
      "symbol library prefixes referenced by boardPath/schematicPath that are not in any table. " +
      "Verdict ok / issues / INCOMPLETE when a requested file cannot be read or parsed.",
    {
      projectPath: z.string(),
      boardPath: z.string().optional(),
      schematicPath: z.string().optional(),
    },
    async (args) => respond(await call("audit_library_tables", args)),
  );

  server.tool(
    "validate_board_file",
    "Read-only structural validation of a saved .kicad_pcb S-expression: required top-level forms, " +
      "layer names against the layers table, segment widths and finite endpoints, via size/drill/" +
      "layer pair (annular ring < 0.1 mm and other heuristics are warnings), zone layers, footprint " +
      "Reference presence/uniqueness, and net codes against top-level net declarations. Returns " +
      "valid=false on structural errors; success=false only when the file cannot be parsed. " +
      "Structural only — no DRC or geometry clearance.",
    { boardPath: z.string() },
    async (args) => respond(await call("validate_board_file", args)),
  );
}
