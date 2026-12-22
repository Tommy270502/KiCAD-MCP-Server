import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";

type Call = (name: string, args: Record<string, unknown>) => Promise<unknown>;

function respond(result: unknown) {
  return { content: [{ type: "text" as const, text: JSON.stringify(result, null, 2) }] };
}

export function registerVerificationTools(server: McpServer, callKicadScript: Function) {
  const call = callKicadScript as Call;

  server.tool(
    "verify_netlist_consistency",
    "Cross-file verification: export the schematic netlist with kicad-cli (in a temp dir, read-only) and " +
      "compare references, pin/pad number sets and per-pin nets against the board's footprints. Net names " +
      "are trimmed and empty/'no-net'/'unconnected-*' values treated as unconnected. Verdict ok / issues / " +
      "INCOMPLETE (INCOMPLETE whenever the netlist cannot be produced, never ok); coverage states the method.",
    {
      schematicPath: z.string(),
      boardPath: z.string(),
      limit: z.number().int().positive().optional().describe("Default 100 mismatches shown"),
    },
    async (args) => respond(await call("verify_netlist_consistency", args)),
  );

  server.tool(
    "audit_fab_rules",
    "File-based DFM audit of a saved board against explicit, overridable prototype fab thresholds: minimum " +
      "track width, via drill, via annular ring, PTH/NPTH pad drill (incl. slots), board bbox vs profile max, " +
      "copper-to-edge clearance (Edge.Cuts bbox approximation), and a drill histogram for quoting. Built-in " +
      "profiles jlcpcb_2layer / jlcpcb_4layer are conservative starting assumptions, not authoritative vendor " +
      "specs. Verdict PASS / REVIEW / FAIL; skipped checks (trace spacing, silkscreen) are listed in coverage.",
    {
      boardPath: z.string(),
      profile: z.string().optional().describe("Default 'jlcpcb_2layer'"),
      overrides: z
        .record(z.number())
        .optional()
        .describe("Threshold overrides in mm, e.g. {minTrackWidthMm: 0.1, edgeClearanceMm: 0.25}"),
    },
    async (args) => respond(await call("audit_fab_rules", args)),
  );

  server.tool(
    "audit_trace_current",
    "Compare routed minimum segment width per net against the IPC-2221 curve fit used by calculate_trace_width " +
      "(reused directly, safety factor applied to area). Per-net currentA / requiredWidthMm / routedMinWidthMm / " +
      "ok / segmentsBelow; missing or unrouted nets are reported as issues. DC steady-state only: vias, zones " +
      "and thermal coupling are not modeled (stated in coverage). Read-only.",
    {
      boardPath: z.string(),
      netCurrents: z.record(z.number().positive()).describe("Net name -> current in amps (> 0)"),
      copperOz: z
        .union([z.literal(0.5), z.literal(1), z.literal(2)])
        .optional()
        .describe("Default 1"),
      tempRiseC: z.number().positive().optional().describe("Default 10"),
      layerClass: z.enum(["external", "internal"]).optional().describe("Default 'external'"),
      safetyFactor: z.number().positive().optional().describe("Default 1.4"),
    },
    async (args) => respond(await call("audit_trace_current", args)),
  );

  server.tool(
    "verify_bom_coverage",
    "Compare a BOM CSV's reference designators against board footprint references: missing_from_bom, " +
      "missing_from_board, duplicate designators, quantity-vs-designator-count issues, and rows without " +
      "designators. Designators split on commas/semicolons/whitespace. Footprints the board marks " +
      "do-not-populate or excluded from the BOM are listed as left_out_on_board, not as missing. Verdict " +
      "ok / issues / INCOMPLETE when the BOM is unreadable. Read-only.",
    {
      boardPath: z.string(),
      bomPath: z.string(),
    },
    async (args) => respond(await call("verify_bom_coverage", args)),
  );
}
