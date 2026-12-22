import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { reply } from "./sourcing.js";
import { textReply } from "./schematic-text.js";
import { boardReply, scorePlacementText, unroutedText } from "./board-text.js";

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
    { boardPath: z.string().optional().describe("Default: the loaded board") },
    async (args) => boardReply(await call("score_placement", args), scorePlacementText),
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
      gapMm: z
        .number()
        .positive()
        .optional()
        .describe("Recorded only; differential impedance is not computed"),
    },
    async (args) => respond(await call("estimate_impedance", args)),
  );

  server.tool(
    "audit_bom",
    'Check the LCSC numbers of a schematic or a BOM CSV. Example: {"schematicPath": "/abs/demo.kicad_sch", ' +
      '"quantity": 5}. Checks: number missing or unknown, stock for all boards, package against footprint, ' +
      "value, capacitor rating against the rail (schematic only), DC bias, equal parts with different " +
      "numbers, and for each Extended part whether an equal Basic or Preferred one saves the fee. " +
      "Reply: number of problems and cost, then one line per finding, problems first. Changes nothing.",
    {
      schematicPath: z
        .string()
        .optional()
        .describe("Any .kicad_sch of the project; all sheets are read"),
      bomPath: z
        .string()
        .optional()
        .describe("Instead: a BOM CSV with designator, value, footprint, LCSC"),
      quantity: z.number().int().positive().optional().describe("Number of boards, default 1"),
    },
    async (args) => reply(await call("audit_bom", args)),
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
    "Write the files JLCPCB's order form takes into a fresh output directory: a Gerber zip (fabrication " +
      "layers and Excellon drill files, plated and non-plated apart), the CPL (Designator, Mid X, Mid Y, " +
      "Layer, Rotation) and, with schematicPath, the BOM (Comment, Designator, Footprint, LCSC Part #), " +
      "plus manifest.json with hashes. 'uploads' names the three files. Parts marked do-not-populate, " +
      "excluded from the BOM or from position files, or valued DNP are left out and listed in " +
      "'not_placed'. 'issues' lists what to solve before ordering: missing or malformed LCSC numbers, " +
      "parts in only one of the two lists, duplicate references. Run DRC and ERC first (preflight); " +
      "afterwards check every part's side and rotation in JLCPCB's placement preview. Never uploads anything.",
    {
      boardPath: z.string(),
      schematicPath: z.string().optional().describe("Needed for the BOM"),
      outputDir: z.string(),
      lcscField: z
        .string()
        .optional()
        .describe(
          "Symbol field with the LCSC number; default: LCSC, LCSC Part #, JLCPCB Part # and the like",
        ),
      force: z
        .boolean()
        .optional()
        .describe(
          "Allow writing into a non-empty directory; default refuses. Old files stay out of the zip",
        ),
    },
    async (args) => respond(await call("export_jlcpcb_package", args)),
  );

  server.tool(
    "check_pin_map",
    "Check symbol/footprint pin consistency: numbered board pads without a net, and (with schematicPath) " +
      "symbol pins without a pad and pads without a pin, from the kicad-cli netlist. Pads without a number " +
      "(mounting holes, paste openings) are ignored. Verdict is INCOMPLETE when the netlist cannot be produced.",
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
    "design_review",
    "Composite, read-only design review in one call: ERC + DRC (diagnosed, with cause/fix hints), placement " +
      "score, schematic/board sync, pin map, decoupling, testpoint and silkscreen audits, unrouted nets and " +
      "copper-by-class. Verdict PASS / REVIEW / FAIL / INCOMPLETE — INCOMPLETE when a requested check could " +
      "not run, never PASS on partial evidence. mode='fab' adds validate_for_manufacturing (and a BOM audit " +
      "when bomPath is given) and applies the stricter placement gate. Never writes the design.",
    {
      boardPath: z.string(),
      schematicPath: z.string().optional(),
      bomPath: z.string().optional().describe("Fab mode only: BOM CSV to audit"),
      mode: z.enum(["review", "fab"]).optional().describe("Default 'review'"),
      runCliChecks: z.boolean().optional().describe("Default true: run kicad-cli ERC/DRC"),
      quantity: z.number().int().positive().optional().describe("BOM quantity, default 1"),
    },
    async (args) => respond(await call("design_review", args)),
  );

  server.tool(
    "explain_erc",
    "Run kicad-cli ERC and explain every violation in plain language: likely cause, a concrete fix, and the " +
      "reported location. Raw descriptions are preserved; unmatched violation types are listed in coverage. " +
      "Read-only.",
    {
      schematicPath: z.string(),
      limit: z.number().int().positive().optional().describe("Default 50"),
    },
    async (args) => respond(await call("explain_erc", args)),
  );

  server.tool(
    "explain_drc",
    "Run kicad-cli DRC and explain every violation in plain language: likely cause, a concrete fix, and the " +
      "reported location (including unconnected items). Raw descriptions are preserved. Read-only.",
    { boardPath: z.string(), limit: z.number().int().positive().optional().describe("Default 50") },
    async (args) => respond(await call("explain_drc", args)),
  );

  server.tool(
    "audit_decoupling",
    "Board-file decoupling audit: every non-capacitor footprint on a power net must have a capacitor on the " +
      "same net + ground within maxDistanceMm (default 5 mm). Reports missing and too-far cases per net. " +
      "Board-only: capacitors not yet placed are invisible. Read-only.",
    {
      boardPath: z.string(),
      maxDistanceMm: z.number().positive().optional().describe("Default 5"),
    },
    async (args) => respond(await call("audit_decoupling", args)),
  );

  server.tool(
    "audit_testpoints",
    "Testpoint coverage: flags boards with no TestPoint footprints and every power/GND net that has no " +
      "testpoint. Detection is by footprint lib_id containing 'testpoint'. Read-only.",
    { boardPath: z.string() },
    async (args) => respond(await call("audit_testpoints", args)),
  );

  server.tool(
    "audit_silkscreen",
    "Silkscreen audit: flags silkscreen text anchors (fp_text and Reference/Value on *.SilkS) falling on a pad " +
      "or within clearanceMm of one. Anchor-point test only — DRC silkscreen clearance is authoritative. Read-only.",
    {
      boardPath: z.string(),
      clearanceMm: z.number().nonnegative().optional().describe("Default 0.25"),
    },
    async (args) => respond(await call("audit_silkscreen", args)),
  );

  server.tool(
    "summarize_copper_by_class",
    "Routed copper (segments only, no vias/zones) grouped by net class inferred from net names: " +
      "power / ground / differential / clock / signal. Per class: nets, segment count, total length, " +
      "average width, layers. Not the project's netclass definitions. Read-only.",
    { boardPath: z.string() },
    async (args) => respond(await call("summarize_copper_by_class", args)),
  );

  server.tool(
    "audit_unrouted",
    "Nets on at least minPads pads (default 2) with no routed segment and no zone pour. Single-pad nets " +
      "(test points, NC) are below the threshold. Read-only.",
    {
      boardPath: z.string().optional().describe("Default: the loaded board"),
      minPads: z.number().int().min(1).optional().describe("Default 2"),
    },
    async (args) => boardReply(await call("audit_unrouted", args), unroutedText),
  );

  server.tool(
    "plan_pattern_instantiation",
    "Turn a circuit pattern into a concrete batch_add_and_connect plan: components with lib_id, value, " +
      "footprint, grid position, and a pin->net map. power/ground tokens map to powerNet/groundNet; other " +
      "net names are used verbatim — confirm them before applying. Read-only; it does not write the schematic.",
    {
      pattern: z.string(),
      originX: z.number().optional().describe("Default 0"),
      originY: z.number().optional().describe("Default 0"),
      spacingMm: z.number().positive().optional().describe("Default 10"),
      powerNet: z.string().optional().describe("Default '+3V3'"),
      groundNet: z.string().optional().describe("Default 'GND'"),
    },
    async (args) => respond(await call("plan_pattern_instantiation", args)),
  );

  server.tool(
    "parse_ltspice_raw",
    "Parse an LTspice binary .raw file: variables and per-vector first/last/min/max/samples summary.",
    { rawPath: z.string() },
    async (args) => respond(await call("parse_ltspice_raw", args)),
  );

  server.tool(
    "preflight",
    "Environment and project readiness check for autonomous work. Read-only. Required: pcbnew import, " +
      "kicad-cli, no KiCad lock files in the project dir. Optional: footprint dir, JLCPCB DB, LTspice, " +
      "auto-snapshot (off is fine). First line: ok, degraded or blocked — stop if blocked; then only what is not fine.",
    {
      projectPath: z.string().optional(),
      boardPath: z.string().optional(),
      schematicPath: z.string().optional(),
    },
    async (args) => {
      const r: any = await call("preflight", args);
      if (r.success === false)
        return textReply(`Preflight did not run: ${r.message || "Unknown error"}`, true);
      const detail = (name: string) =>
        `${name}: ${[r.checks?.[name]?.detail ?? ""].flat().join(", ")}`;
      const passed = Object.values<any>(r.checks ?? {}).filter((c) => c.ok).length;
      const lines = [
        `${r.verdict}: ${passed} of ${Object.keys(r.checks ?? {}).length} checks passed`,
      ];
      for (const name of r.blocking ?? []) lines.push(`BLOCKING ${detail(name)}`);
      for (const name of r.degraded ?? []) lines.push(`missing (optional) ${detail(name)}`);
      if (r.off?.length) lines.push(`off by choice: ${r.off.join(", ")}`);
      return textReply(lines.join("\n"));
    },
  );

  server.tool(
    "get_project_profile",
    "Read the project delegation profile (.kicad-mcp/profile.json) over built-in defaults: powerNet, " +
      "groundNet, placementPassScore, decouplingMaxMm. Read-only.",
    { projectPath: z.string() },
    async (args) => respond(await call("get_project_profile", args)),
  );

  server.tool(
    "set_project_profile",
    "Merge an update into .kicad-mcp/profile.json (sidecar only; never touches design files). " +
      "Keys: powerNet, groundNet, placementPassScore, decouplingMaxMm.",
    { projectPath: z.string(), update: z.record(z.unknown()) },
    async (args) => respond(await call("set_project_profile", args)),
  );

  server.tool(
    "apply_pattern",
    "Apply a circuit pattern with a safety loop: snapshot, place via batch_add_and_connect, verify with " +
      "ERC, and restore the snapshot if ERC reports errors. Refuses when KiCad lock files are present. " +
      "Power/ground nets default from the project profile.",
    {
      schematicPath: z.string(),
      pattern: z.string(),
      originX: z.number().optional().describe("Default 0"),
      originY: z.number().optional().describe("Default 0"),
      spacingMm: z.number().positive().optional().describe("Default 10"),
      powerNet: z.string().optional().describe("Default from project profile, else '+3V3'"),
      groundNet: z.string().optional().describe("Default from project profile, else 'GND'"),
      verifyWithErc: z.boolean().optional().describe("Default true"),
      restoreOnFailure: z.boolean().optional().describe("Default true"),
    },
    async (args) => respond(await call("apply_pattern", args)),
  );

  server.tool(
    "design_context",
    "One-call orientation bundle: board and schematic summaries, project profile, and DRC/ERC counts. " +
      "Read-only; sections that cannot run are reported as not-run, never guessed.",
    {
      boardPath: z.string().optional(),
      schematicPath: z.string().optional(),
      runCliChecks: z.boolean().optional().describe("Default true"),
    },
    async (args) => respond(await call("design_context", args)),
  );
}
