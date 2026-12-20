import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";

type Call = (name: string, args: Record<string, unknown>) => Promise<unknown>;

function respond(result: unknown) {
  return { content: [{ type: "text" as const, text: JSON.stringify(result, null, 2) }] };
}

export function registerQualityTools(server: McpServer, callKicadScript: Function) {
  const call = callKicadScript as Call;

  server.tool(
    "diff_snapshots",
    "Compare two project snapshots (directories produced by snapshot_project): added/removed/modified files, " +
      "plus board footprint and schematic component changes by reference. Read-only evidence for what changed " +
      "between checkpoints.",
    { snapshotA: z.string(), snapshotB: z.string() },
    async (args) => respond(await call("diff_snapshots", args)),
  );

  server.tool(
    "restore_snapshot",
    "Restore a project directory from a snapshot. Refuses same-path restores; by default takes a pre-restore " +
      "snapshot first so the restore itself is reversible.",
    {
      snapshotPath: z.string(),
      projectPath: z.string(),
      preRestoreSnapshot: z.boolean().optional().describe("Default true"),
    },
    async (args) => respond(await call("restore_snapshot", args)),
  );

  server.tool(
    "score_placement",
    "Score a board's placement 0-100 with named deductions: footprints outside the Edge.Cuts outline, " +
      "courtyard bounding-box overlaps, and decoupling capacitors far from their power pin. Heuristics are " +
      "labelled as such in coverage; a high score is not a DRC pass.",
    { boardPath: z.string() },
    async (args) => respond(await call("score_placement", args)),
  );

  server.tool(
    "audit_sync",
    "Pre-flight schematic-to-board sync audit: references only in the schematic, only on the board, " +
      "footprint mismatches, and footprints without a position. Run before sync_schematic_to_board.",
    { schematicPath: z.string(), boardPath: z.string() },
    async (args) => respond(await call("audit_sync", args)),
  );

  server.tool(
    "measure_pair_skew",
    "Measure total routed length per net and the skew between a differential pair. Give netA/netB for one " +
      "pair, or omit both to scan all *_P/*_N pairs on the board.",
    {
      boardPath: z.string(),
      netA: z.string().optional(),
      netB: z.string().optional(),
    },
    async (args) => respond(await call("measure_pair_skew", args)),
  );

  server.tool(
    "calculate_trace_width",
    "Minimum trace width (mm) from current, copper weight and temperature-rise class, using IPC-2221 " +
      "minimum cross-section tables. Minimums only; derate for high ambient or poor airflow.",
    {
      currentA: z.number().positive(),
      copperOz: z.union([z.literal(0.5), z.literal(1), z.literal(2)]),
      tempRiseC: z.number().optional().describe("Default 20"),
      layer: z.enum(["internal", "external"]).optional().describe("Default internal"),
      safetyFactor: z.number().positive().optional().describe("Default 1.0"),
    },
    async (args) => respond(await call("calculate_trace_width", args)),
  );

  server.tool(
    "estimate_impedance",
    "Single-ended impedance estimate (Wheeler's equations, Hammerstad-corrected microstrip / stripline). " +
      "No solder-mask or via correction; expect ±10% — verify with a field solver for high-speed work.",
    {
      layerType: z.enum(["microstrip", "stripline"]),
      dielectricHeightMm: z.number().positive(),
      er: z.number().gt(1),
      widthMm: z.number().positive(),
      copperThicknessMm: z.number().positive().optional().describe("Default 0.035 (1 oz)"),
      gapMm: z.number().positive().optional().describe("Recorded only; differential impedance is not computed"),
    },
    async (args) => respond(await call("estimate_impedance", args)),
  );

  server.tool(
    "audit_bom",
    "Audit a BOM CSV: missing designators/footprints/LCSC numbers, duplicate designators, and — when the " +
      "local JLCPCB database is downloaded — out-of-stock parts, Extended parts, and an estimated component " +
      "cost at the given quantity (first price break only).",
    { bomPath: z.string(), quantity: z.number().int().positive().optional().describe("Default 1") },
    async (args) => respond(await call("audit_bom", args)),
  );

  server.tool(
    "validate_for_manufacturing",
    "Manufacturing pre-flight on a saved board: Edge.Cuts outline presence/closure, footprints present and " +
      "placed, fiducial heuristic, and kicad-cli DRC (on a throwaway report; the board is not modified). " +
      "Verdict READY / READY_WITH_WARNINGS / NOT READY / INCOMPLETE. Does not prove drill size, silkscreen " +
      "clearance, or stackup compatibility.",
    { boardPath: z.string(), runCliDrc: z.boolean().optional().describe("Default true") },
    async (args) => respond(await call("validate_for_manufacturing", args)),
  );

  server.tool(
    "export_jlcpcb_package",
    "Build a JLCPCB-ready package into a fresh output directory with kicad-cli: Gerbers, drill, position " +
      "file, and (with schematicPath) BOM, plus a manifest.json with hashes. Never uploads anything.",
    {
      boardPath: z.string(),
      schematicPath: z.string().optional(),
      outputDir: z.string(),
      force: z.boolean().optional().describe("Allow writing into a non-empty directory; default refuses"),
    },
    async (args) => respond(await call("export_jlcpcb_package", args)),
  );

  server.tool(
    "check_pin_map",
    "Check symbol/footprint pin consistency: unconnected board pads, and (with schematicPath) pad-count " +
      "mismatches between the kicad-cli netlist and the placed footprints. Verdict is INCOMPLETE when the " +
      "netlist cannot be produced.",
    { schematicPath: z.string().optional(), boardPath: z.string() },
    async (args) => respond(await call("check_pin_map", args)),
  );

  server.tool(
    "plan_panel",
    "Plan a panel: panel dimensions for cols x rows copies of a board with rails and spacing. Read-only.",
    {
      boardPath: z.string(),
      cols: z.number().int().positive(),
      rows: z.number().int().positive(),
      railWidthMm: z.number().nonnegative().optional().describe("Default 5"),
      spacingMm: z.number().nonnegative().optional().describe("Default 3"),
    },
    async (args) => respond(await call("plan_panel", args)),
  );

  server.tool(
    "generate_panel_pcb",
    "Generate a panel .kicad_pcb by tiling footprints, tracks and graphics of the source board. Zones are " +
      "not duplicated (re-create copper pours, then refill_zones). Writes only the new output file.",
    {
      boardPath: z.string(),
      outputPath: z.string(),
      cols: z.number().int().positive(),
      rows: z.number().int().positive(),
      railWidthMm: z.number().nonnegative().optional().describe("Default 5"),
      spacingMm: z.number().nonnegative().optional().describe("Default 3"),
    },
    async (args) => respond(await call("generate_panel_pcb", args)),
  );

  server.tool(
    "list_patterns",
    "List circuit pattern templates (decoupling, I2C bus, crystal, LDO power stage) that return concrete " +
      "component and wiring plans to instantiate with batch_add_and_connect.",
    {},
    async () => respond(await call("list_patterns", {})),
  );

  server.tool(
    "get_pattern",
    "Get one circuit pattern's component list (lib_id, value, suggested footprint) and wiring plan.",
    { pattern: z.string() },
    async (args) => respond(await call("get_pattern", args)),
  );

  server.tool(
    "check_ltspice",
    "Report whether an LTspice executable is available (LTSPICE_PATH, PATH, or the Windows install path).",
    {},
    async () => respond(await call("check_ltspice", {})),
  );

  server.tool(
    "run_ltspice_headless",
    "Run LTspice in batch mode (-b) on a .asc/.cir circuit and return artifacts plus parsed .log " +
      "measurements. Verdict INCOMPLETE when LTspice is not installed.",
    {
      circuitPath: z.string(),
      outputDir: z.string().optional().describe("Default: circuit directory"),
      timeoutS: z.number().positive().optional().describe("Default 300"),
    },
    async (args) => respond(await call("run_ltspice_headless", args)),
  );

  server.tool(
    "parse_ltspice_raw",
    "Parse an LTspice binary .raw file: variables and per-vector first/last/min/max/samples summary.",
    { rawPath: z.string() },
    async (args) => respond(await call("parse_ltspice_raw", args)),
  );
}
