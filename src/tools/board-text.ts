/**
 * Short text replies for the board tools.
 *
 * The Python commands answer with dictionaries that other code reads. A small model
 * pays for every quote and brace of them, so these functions turn a reply into lines:
 * the verdict first, then one line per item. Nothing is left out without a count.
 */
import { reportsAppliedWork } from "./failure-as-error.js";

type Dict = Record<string, any>;
export type TextReply = { content: Array<{ type: "text"; text: string }>; isError?: true };
export type Formatter = (result: Dict) => string | string[];

/** Millimetres (or degrees) without float noise. */
export function num(value: unknown, digits = 2): string {
  const n = Number(value);
  return Number.isFinite(n) ? String(Number(n.toFixed(digits))) : "?";
}

export function xy(p: Dict | undefined, digits = 2): string {
  return p ? `(${num(p.x, digits)}, ${num(p.y, digits)})` : "(?, ?)";
}

/** `items` as lines; past `max`, how many are missing and how to get them. */
export function listed(items: string[], max: number, more: string): string[] {
  if (items.length <= max) return items;
  return [...items.slice(0, max), `... ${items.length - max} more: ${more}`];
}

/** Notes that belong to a reply whatever the command: unsaved work, a switched board. */
function notes(result: Dict): string[] {
  const out: string[] = (result.warnings ?? []).map((w: unknown) => `Warning: ${w}`);
  if (result.autoSave?.error) out.push(`NOT SAVED: ${result.autoSave.error}`);
  const moved = String(result.boardSwitchWarning ?? "");
  if (moved.includes(" instead of ")) out.push(`Note: ${moved}`);
  if (result._backend_note) out.push(`Note: ${result._backend_note}`);
  return out;
}

/** The reply as text. A command that built its own `text` is passed on as it is. */
export function boardReply(result: unknown, format?: Formatter): TextReply {
  if (typeof result !== "object" || result === null) {
    return { content: [{ type: "text", text: String(result) }] };
  }
  const r = result as Dict;
  const failed = r.success === false;
  let lines: string[];
  if (typeof r.text === "string") lines = [r.text];
  else if (failed) {
    const detail = String(r.errorDetails ?? "").split("\nTraceback")[0];
    lines = [`FAILED: ${r.message ?? "no reason given"}`];
    if (detail && detail !== r.message) lines.push(detail);
  } else lines = format ? [format(r)].flat() : [String(r.message ?? "Done.")];
  const text = [...lines, ...notes(r)].filter((l) => l !== "").join("\n");
  const isError = failed && !reportsAppliedWork(r);
  return { content: [{ type: "text", text }], ...(isError ? { isError: true as const } : {}) };
}

function counts(types: Dict | undefined): string {
  const all = Object.entries(types ?? {}).sort((a, b) => Number(b[1]) - Number(a[1]));
  return all.length ? ` (${all.map(([k, n]) => `${n} ${k}`).join(", ")})` : "";
}

/** `DRC: 1 errors (1 clearance), 0 warnings, 0 unconnected`. */
export function drcLine(drc: Dict | undefined): string {
  if (!drc || drc.notVerified) return `DRC: not verified: ${drc?.notVerified ?? "it did not run"}`;
  return (
    `DRC: ${drc.errors} errors${counts(drc.errorTypes)}, ` +
    `${drc.warnings} warnings${counts(drc.warningTypes)}, ${drc.unconnected.length} unconnected`
  );
}

export function autorouteText(r: Dict): string[] {
  const stats = r.board_stats ?? {};
  const nets = r.nets ?? {};
  const done =
    nets.routed === undefined
      ? "Routed, completeness not verified"
      : `Routed ${nets.routed} of ${nets.total} nets`;
  const out = [
    `${done} in ${num(r.elapsed_seconds, 1)} s (${r.mode}): ${stats.tracks} tracks, ` +
      `${num(stats.trackLengthMm, 1)} mm, ${stats.vias} vias. Saved.`,
  ];
  const open: string[] = r.drc?.unconnected ?? [];
  if (open.length) {
    out.push(`Unrouted connections (${open.length}):`);
    out.push(
      ...listed(
        open.map((c) => `  ${c}`),
        30,
        "run_drc lists all",
      ),
    );
  }
  out.push(drcLine(r.drc));
  if (r.best_attempt) out.push(`Best of ${r.attempts.length} attempts: number ${r.best_attempt}.`);
  if (r.time_budget_reached)
    out.push("The time budget ended the run: raise timeout and call again.");
  if (r.netsLeftOutCount) out.push(`Nets left out on request: ${r.netsLeftOutCount}.`);
  if (r.tracksKeptOffLayers?.length) out.push(`No tracks on: ${r.tracksKeptOffLayers.join(", ")}.`);
  if (r.router_settings_rejected?.length)
    out.push(`Settings the router does not know: ${r.router_settings_rejected.join(", ")}.`);
  if (r.kicad_rules?.ignored?.length)
    out.push(`Rule files the router ignored: ${r.kicad_rules.ignored.join(", ")}.`);
  if (r.netClasses?.warning) out.push(`Net classes: ${r.netClasses.warning}`);
  if (r.dsn_path) out.push(`Kept: ${r.dsn_path}, ${r.ses_path}`);
  return out;
}

/** A sync reply: counts, new parts per sheet, one line per change to an existing part. */
export function syncText(r: Dict): string[] {
  const added = new Set((r.footprints_added ?? []).map((f: Dict) => f.reference));
  const perSheet = Object.entries((r.added_per_sheet ?? {}) as Record<string, string[]>);
  const out = [
    `${r.dryRun ? "Preview, nothing saved" : "Board updated and saved"}: ${added.size} parts added, ` +
      `${r.nets_added?.length ?? 0} nets added, ${r.pads_assigned} pads have their net.`,
  ];
  for (const [sheet, refs] of perSheet) out.push(`New from sheet ${sheet}: ${refs.join(", ")}`);
  if (added.size) out.push("New parts lie in rows beside the outline: place them next.");
  const changes: string[] = [];
  for (const c of r.footprints_renamed ?? []) changes.push(`renamed ${describe(c)}`);
  for (const c of r.footprints_replaced ?? []) changes.push(`footprint replaced ${describe(c)}`);
  for (const c of r.footprints_deleted ?? []) changes.push(`deleted ${describe(c)}`);
  for (const c of (r.footprints_updated ?? []).map(describe)) {
    if (added.has(c.split(":")[0])) continue;
    const parts = c.split(", ");
    const fields = parts.filter((x: string) => /(^|: )field '/.test(x));
    const other = parts.filter((x: string) => !fields.includes(x));
    const names = fields.map((x: string) => x.replace(/^.*field '(.*)'$/, "$1")).join(", ");
    changes.push(
      `updated ${[c.split(":")[0], ...other.map((x: string) => x.replace(/^[^:]*: /, ""))].join(" ")}` +
        (names ? ` fields ${names}` : ""),
    );
  }
  for (const c of r.pads_changed ?? []) {
    if (!added.has(String(c).split("/")[0])) changes.push(String(c).replace("/", ".") + " (net)");
  }
  if (changes.length) {
    out.push(`Changes to parts on the board (${changes.length}):`);
    out.push(...listed(changes, 60, "the count is complete, the list is not").map((c) => `  ${c}`));
  }
  for (const s of r.footprints_skipped ?? [])
    out.push(`NOT added ${s.reference} (${s.footprint || "no footprint"}): ${s.reason}`);
  if (r.unmatched_pad_count) out.push(`Pads without a net: ${r.unmatched_pad_count}.`);
  return out;
}

function describe(change: unknown): string {
  if (typeof change !== "object" || change === null) return String(change);
  const c = change as Dict;
  const rest = Object.entries(c).filter(([k]) => k !== "reference");
  const values = rest.map(([k, v]) => `${k} ${Array.isArray(v) ? v.join("; ") : v}`);
  return [c.reference, ...values].filter(Boolean).join(" ");
}

/** The sync's own warning about unwired pads names every one; the reply only counts them. */
export function syncReply(result: unknown): TextReply {
  if (typeof result !== "object" || result === null) return boardReply(result);
  const r = result as Dict;
  const warnings = (r.warnings ?? []).filter(
    (w: string) => !/have no net in the schematic/.test(w),
  );
  return boardReply({ ...r, warnings }, syncText);
}

/** `C5 100n 0603 (12.3, 4.5) 90° back`. The library name is left out: it is long and rarely asked. */
export function componentListText(r: Dict): string[] {
  const rows: Dict[] = r.components ?? [];
  const byName = (a: Dict, b: Dict) =>
    String(a.reference).localeCompare(String(b.reference), "en", { numeric: true });
  const out = [`${rows.length} parts (mm; back = bottom side):`];
  for (const c of [...rows].sort(byName)) {
    const back = /^B\.|bottom/i.test(String(c.layer ?? "")) ? " back" : "";
    const footprint = String(c.footprint ?? "")
      .split(":")
      .pop();
    out.push(
      `${c.reference} ${c.value ?? ""} ${footprint} ${xy(c.position)} ${num(c.rotation, 1)}°${back}`,
    );
    for (const p of c.pads ?? []) {
      out.push(`  ${p.number} ${p.net || "-"} (${num(p.x, 3)}, ${num(p.y, 3)})`);
    }
  }
  return out;
}

export function componentPadsText(r: Dict, unit = "mm"): string[] {
  const pads: Dict[] = r.pads ?? [];
  const out = [
    `${r.reference} at ${xy(r.componentPosition)}, ${pads.length} pads (${unit}): pin, net, centre, size`,
  ];
  for (const p of pads) {
    const drill = p.drillSize ? ` drill ${num(p.drillSize)}` : "";
    out.push(
      `${p.number || "-"} ${p.net || "no net"} ${xy(p.position, 3)} ` +
        `${num(p.size?.x)}x${num(p.size?.y)}${drill}`,
    );
  }
  return out;
}

export function boardInfoText(r: Dict): string[] {
  const live = r.boardInfo as Dict | undefined;
  const b: Dict = live ?? r.board ?? {};
  const size = b.size ?? {};
  const unit = size.unit ?? "mm";
  const hasOutline = Number(size.width) > 0 && Number(size.height) > 0;
  const out = [
    hasOutline
      ? `Board ${num(size.width)} x ${num(size.height)} ${unit}`
      : "Board without an outline: call setup_board with a size",
  ];
  if (b.filename) out.push(`File: ${b.filename}`);
  if (live) {
    out.push(
      `${live.componentCount} parts, ${live.trackCount} tracks, ${live.viaCount} vias, ` +
        `${live.netCount} nets (open in KiCad)`,
    );
  }
  const copper = (b.layers ?? []).filter((l: Dict) => /signal|power|mixed|jumper/i.test(l.type));
  if (copper.length) out.push(`Copper layers: ${copper.map((l: Dict) => l.name).join(", ")}`);
  return out;
}

const DEDUCTIONS: Record<string, string> = {
  outline_missing: "No outline: call setup_board with a size",
  outside_outline: "Outside the outline",
  courtyard_overlap: "Courtyards overlap",
  decoupling_distance: "Capacitor more than 5 mm from its supply pin's part",
};

export function scorePlacementText(r: Dict): string[] {
  const kinds = new Map<string, { points: number; items: string[] }>();
  for (const d of (r.deductions ?? []) as Dict[]) {
    const kind = kinds.get(d.kind) ?? { points: 0, items: [] };
    kind.points += Number(d.points);
    kind.items.push((d.references ?? []).join("/"));
    kinds.set(d.kind, kind);
  }
  const out = [
    `Placement ${r.score}/100 (${r.verdict}), ${r.coverage?.footprints ?? "?"} parts. ` +
      "A heuristic: DRC decides.",
  ];
  for (const [kind, { points, items }] of kinds) {
    const names = [...new Set(items)].filter(Boolean);
    const shown = listed(names, 40, "check_courtyard_overlaps lists overlaps").join(", ");
    out.push(
      `-${points} ${DEDUCTIONS[kind] ?? kind}${names.length ? ` (${names.length})` : ""}${shown ? `: ${shown}` : ""}`,
    );
  }
  return out;
}

export function unroutedText(r: Dict): string[] {
  const issues: Dict[] = r.issues ?? [];
  const note = "Nets that are only partly routed are not found here: run_drc lists those.";
  if (!issues.length) return [`Every one of ${r.nets_checked} nets has a track or a pour.`, note];
  const nets = issues.map((i) => `${i.net} (${i.pad_count} pads)`);
  return [
    `${issues.length} of ${r.nets_checked} nets have no track and no pour:`,
    nets.join(", "),
    note,
  ];
}

export function courtyardText(r: Dict): string[] {
  const s = r.summary ?? {};
  const overlaps: Dict[] = r.overlaps ?? [];
  const beyond: Dict[] = r.boundary_violations ?? [];
  const out = [
    `${overlaps.length} courtyard overlaps, ${beyond.length} courtyards past the outline, ` +
      `${s.checked} parts checked.`,
  ];
  if (!s.board_outline_mm) out.push("Outline: not verified: the board has none.");
  const pairs = overlaps.map(
    (o) =>
      `  ${o.a} and ${o.b}: ${num(o.overlap_x_mm)} x ${num(o.overlap_y_mm)} mm` +
      (o.estimated ? " (estimated, no courtyard drawn)" : ""),
  );
  out.push(...listed(pairs, 60, "limit the check with refs"));
  const past = beyond.map((b) => {
    const sides = Object.entries(b.exceeds ?? {}).map(([side, v]) => `${side} ${num(v)} mm`);
    return `  ${b.ref} past the outline: ${sides.join(", ")}`;
  });
  out.push(...listed(past, 60, "limit the check with refs"));
  return out;
}

export function placementClearanceText(r: Dict): string[] {
  const found: Dict[] = r.violations ?? [];
  if (!found.length) return ["No placement conflicts."];
  const kinds = new Map<string, string[]>();
  for (const v of found) {
    const pair = [v.a, v.b].filter(Boolean).join("/");
    kinds.set(v.type, [...(kinds.get(v.type) ?? []), pair]);
  }
  const out = [`${found.length} placement conflicts:`];
  for (const [kind, pairs] of kinds) {
    const shown = listed(pairs, 60, "limit the check with refs").join(", ");
    out.push(`${kind} (${pairs.length}): ${shown}`);
  }
  return out;
}

export function pourText(r: Dict): string[] {
  const p = r.pour;
  if (!p) return [String(r.message ?? "Zone added.")];
  return [
    `Zone added on ${p.layer} for ${p.net || "no net"}, ${p.pointCount} corners, ` +
      `priority ${p.priority}. Not filled yet: call refill_zones.`,
  ];
}

export function suggestText(r: Dict): string[] {
  const out = [String(r.message)];
  if (r.relations?.length) {
    out.push("Relations used (change single ones with place_parts):");
    out.push(...r.relations.map((l: string) => `  ${l}`));
  }
  const spots = Object.entries((r.proposals ?? {}) as Record<string, number[]>);
  if (!r.applied && spots.length) {
    out.push("Positions, nothing changed yet (apply: true writes them):");
    out.push(
      spots.map(([ref, [x, y, a]]) => `${ref} (${num(x)}, ${num(y)}) ${num(a)}°`).join("; "),
    );
  }
  return out;
}
