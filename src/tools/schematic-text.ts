/**
 * Replies of the schematic tools as short text lines.
 *
 * A reply is paid for in the model's context, and the client wraps it in JSON
 * once more, so every quote and newline of a JSON reply costs extra.
 */

/** A tool reply of plain text; `failed` marks it as an error for the client. */
export function textReply(text: string, failed = false) {
  const content = [{ type: "text" as const, text }];
  return failed ? { content, isError: true } : { content };
}

/** A number without float noise: 50.8, not 50.800000000000004. */
export function num(value: unknown): string {
  const n = Number(value);
  return Number.isFinite(n) ? String(Number(n.toFixed(4))) : "?";
}

type Point = { x: number; y: number } | [number, number];

/** `(x, y)`, from either form of a point. */
export function at(point: Point | null | undefined): string {
  if (!point) return "(?, ?)";
  const [x, y] = Array.isArray(point) ? point : [point.x, point.y];
  return `(${num(x)}, ${num(y)})`;
}

export interface PinReport {
  number: string;
  name?: string;
  x: number;
  y: number;
  side: "left" | "right" | "top" | "bottom";
  /** The net it is on; null when it is open. Absent when nets were not asked for. */
  net?: string | null;
  noConnect?: boolean;
}

export interface PartReport {
  reference: string;
  symbol: string;
  value?: string;
  position: Point;
  requested?: Point;
  rotation?: number;
  mirror?: string;
  unit?: number;
  units?: number;
  pins?: PinReport[];
  pins_error?: string;
}

/** Parts with at most this many pins are told on one line. */
const INLINE_PINS = 3;
const SIDES = ["left", "right", "top", "bottom"] as const;

function pinLabel(numbers: string[], pin: PinReport): string {
  const named = pin.name && pin.name !== "~" && pin.name !== pin.number;
  return numbers.join("+") + (named ? ` ${pin.name}` : "");
}

function pinNet(pin: PinReport): string {
  if (pin.noConnect && !pin.net) return " nc";
  if (pin.net === undefined) return "";
  return pin.net === null ? " open" : ` = ${pin.net}`;
}

/** Pins stacked on one point (an exposed pad's GND pins) become one entry. */
function stacked(pins: PinReport[]): { numbers: string[]; pin: PinReport }[] {
  const out = new Map<string, { numbers: string[]; pin: PinReport }>();
  for (const pin of pins) {
    const key = [pin.x, pin.y, pin.side, pin.name, pin.net].join("|");
    const same = out.get(key);
    if (same) same.numbers.push(pin.number);
    else out.set(key, { numbers: [pin.number], pin });
  }
  return [...out.values()];
}

/**
 * One part: its line, then for a chip one line per side, with the coordinate the
 * side's pins share written once.
 */
export function partLines(part: PartReport): string[] {
  let head = `${part.reference} ${part.symbol}`;
  if (part.units && part.units > 1) head += ` unit ${part.unit}/${part.units}`;
  head += ` at ${at(part.position)} rot ${num(part.rotation ?? 0)}`;
  if (part.mirror) head += ` mirror ${part.mirror}`;
  if (part.requested && at(part.requested) !== at(part.position))
    head += `, snapped from ${at(part.requested)}`;
  const pins = stacked(part.pins ?? []);
  if (part.pins_error) return [`${head}: ${part.pins_error}`];
  if (pins.length === 0) return [head];
  if (pins.length <= INLINE_PINS) {
    const list = pins.map(
      ({ numbers, pin }) => `${pinLabel(numbers, pin)} ${at(pin)} ${pin.side}${pinNet(pin)}`,
    );
    return [`${head}: ${list.join(", ")}`];
  }
  const lines = [head];
  for (const side of SIDES) {
    const [shared, along] = side === "left" || side === "right" ? ["x", "y"] : ["y", "x"];
    const groups = new Map<string, typeof pins>();
    for (const entry of pins.filter((p) => p.pin.side === side)) {
      const key = num((entry.pin as any)[shared]);
      groups.set(key, [...(groups.get(key) ?? []), entry]);
    }
    for (const [key, group] of groups) {
      group.sort((a, b) => (a.pin as any)[along] - (b.pin as any)[along]);
      const list = group.map(
        ({ numbers, pin }) =>
          `${pinLabel(numbers, pin)} ${along}=${num((pin as any)[along])}${pinNet(pin)}`,
      );
      lines.push(`  ${side} ${shared}=${key}: ${list.join(", ")}`);
    }
  }
  return lines;
}

/** What KiCad sets on a new part; only a flag that differs is worth a word. */
const USUAL_FLAGS: Record<string, boolean> = {
  excludeFromSim: false,
  inBom: true,
  onBoard: true,
  inPosFiles: true,
  dnp: false,
};

/** One part's fields: a visible one with where it stands, a hidden one without. */
export function componentLines(part: any): string[] {
  const head = [part.reference, part.symbol].filter(Boolean).join(" ");
  const mirror = part.mirror ? ` mirror ${part.mirror}` : "";
  const lines = [
    part.position
      ? `${head} at ${at(part.position)} rot ${num(part.position.angle ?? 0)}${mirror}`
      : `${head} at an unknown position`,
  ];
  for (const [name, f] of Object.entries<any>(part.fields ?? {})) {
    if (!f.value || f.value === "~") {
      if (name === "Footprint") lines.push("  Footprint: none set");
      continue;
    }
    const turned = f.angle ? ` rot ${num(f.angle)}` : "";
    lines.push(`  ${name}: ${f.value}` + (f.hidden ? "" : ` ${at(f)}${turned}`));
  }
  const flags = Object.entries(part.flags ?? {})
    .filter(([name, on]) => USUAL_FLAGS[name] !== on)
    .map(([name, on]) => `${name}=${on}`);
  if (flags.length) lines.push(`Flags: ${flags.join(", ")}`);
  return lines;
}

const fileName = (path: string) => path.split(/[\\/]/).pop() ?? path;

function count(n: number, one: string): string {
  return `${n} ${one}${n === 1 ? "" : "s"}`;
}

/** An ERC result: the counts, then every group in full. */
export function ercLines(result: any, given: string): string[] {
  const by = result.summary?.by_severity ?? {};
  const counts = [count(by.error ?? 0, "error"), count(by.warning ?? 0, "warning")];
  for (const [name, n] of Object.entries<number>(by))
    if (name !== "error" && name !== "warning" && n > 0) counts.push(`${n} ${name}`);
  const checked = fileName(result.checkedFile ?? given);
  const lines = [`ERC of ${checked}: ${counts.join(", ")}`];
  if (result.isSubSheet)
    lines.push(
      `${fileName(given)} is a sub-sheet, so the whole project was checked from its root ` +
        `${result.checkedFile} (sheetOnly: true checks the sheet alone).`,
    );
  for (const g of result.groups ?? []) {
    const sheet = g.sheet ? `, sheet ${g.sheet}` : "";
    const message = g.message ? ` ${g.message}:` : "";
    const separator = g.where.some((w: string) => w.includes(", ")) ? "; " : ", ";
    lines.push(
      `${g.type} (${g.severity}) x${g.count}${sheet}:${message} ${g.where.join(separator)}`,
    );
  }
  return lines;
}

/** Nets with more pins than this are counted, not listed. */
const NET_PINS_SHOWN = 12;

/** `NET: U1.2, R1.1`, or the number of pins of a large net. */
function wireNet(net: { name: string; pins: string[] }): string {
  return net.pins.length > NET_PINS_SHOWN
    ? `${net.name} (${net.pins.length} pins)`
    : `${net.name} (${net.pins.join(", ")})`;
}

/** What was drawn: a line per wire with what its ends stand on, then the nets. */
export function wireLines(result: any): string[] {
  const wires: any[] = result.wires ?? [];
  const end = (e: any) => {
    const what = e.on || (e.joinsWire ? "wire" : "");
    const moved = e.movedFrom ? ` snapped from ${at(e.movedFrom)}` : "";
    return (what ? `${what} ${at(e.position)}` : at(e.position)) + moved;
  };
  const lines = [wires.length === 1 ? "Added 1 wire" : `Added ${wires.length} wires`];
  wires.forEach((w, i) => {
    const via = w.via?.length ? ` via ${w.via.join(", ")}` : "";
    lines.push(`${i + 1}: ${end(w.start)}${via} -> ${end(w.end)}`);
    for (const warning of w.warnings ?? []) lines.push(`  ⚠ ${warning}`);
  });
  if (result.nets?.length) lines.push(`Nets now: ${result.nets.map(wireNet).join("; ")}`);
  if (result.netsMissing) lines.push(`Nets not checked: ${result.netsMissing}`);
  return lines;
}

type NetPin = { component: string; pin: string };

/** `U1.2, R1.1` */
export function pinList(pins: NetPin[]): string {
  return pins.map((p) => `${p.component}.${p.pin}`).join(", ") || "no pins";
}

function rootNote(result: any, given: string): string {
  if (!result.root) return "";
  return result.isSubSheet
    ? `, from KiCad's netlist of the project root ${fileName(result.root)}`
    : `, from KiCad's netlist of ${fileName(given)}`;
}

/** Nets with their pins; those with a single pin, and open pins, at the end. */
export function netLines(result: any, given: string): string[] {
  const nets: { name: string; connections: NetPin[] }[] = result.nets ?? [];
  const several = nets.filter((n) => n.connections.length > 1);
  const single = nets.filter((n) => n.connections.length === 1);
  const empty = nets.filter((n) => n.connections.length === 0);
  const lines = [
    result.isSubSheet
      ? `${nets.length} nets with a pin on ${fileName(given)}${rootNote(result, given)}`
      : `${nets.length} nets${rootNote(result, given)}`,
  ];
  if (result.source === "traced") {
    const why = result.sourceNote ? ` (${result.sourceNote})` : "";
    lines.push(
      `Traced from labels and wires, not from KiCad's netlist${why}: unnamed nets are missing`,
    );
  }
  for (const n of several) lines.push(`${n.name}: ${pinList(n.connections)}`);
  if (single.length)
    lines.push(
      `With one pin only (${single.length}): ` +
        single.map((n) => `${n.name}: ${pinList(n.connections)}`).join("; "),
    );
  if (empty.length)
    lines.push(`Without a pin (${empty.length}): ${empty.map((n) => n.name).join(", ")}`);
  const open = Object.entries<string[]>(result.openPins ?? {});
  if (open.length) {
    const total = open.reduce((sum, [, pins]) => sum + pins.length, 0);
    const parts = open.map(([ref, pins]) => `${ref} ${pins.length}`).join(", ");
    lines.push(`Open pins, no-connect marks included (${total}): ${parts}`);
  }
  return lines;
}

/** Parts grouped by value and footprint, then the nets as in netLines. */
export function netlistLines(result: any, given: string): string[] {
  const { components, nets } = result.netlist;
  const kinds = new Map<string, string[]>();
  for (const c of components) {
    const kind = `${c.value || "no value"}, ${c.footprint || "no footprint"}`;
    kinds.set(kind, [...(kinds.get(kind) ?? []), c.reference]);
  }
  const openPins: Record<string, string[]> = {};
  const connected = nets.filter((n: any) => {
    if (!n.name.startsWith("unconnected-(")) return true;
    for (const p of n.connections) (openPins[p.component] ??= []).push(p.pin);
    return false;
  });
  // The netlist is the whole project's, also when a sub-sheet was given.
  const whole = { ...result, isSubSheet: false, nets: connected, openPins };
  return [
    `${components.length} parts${rootNote(result, given)}`,
    ...[...kinds].map(([kind, refs]) => `${refs.join(", ")}: ${kind}`),
    ...netLines({ ...whole, root: undefined }, given),
  ];
}

/** The net at a point: its name, what is on it, and its wires. */
export function wireNetLines(result: any): string[] {
  const name = result.net ?? "(no name)";
  const lines = [
    `Net at ${at(result.query_point)}: ${name}${result.netIsUnnamed ? " (unnamed; KiCad's own name)" : ""}`,
    `Pins: ${pinList(result.pins ?? [])}`,
  ];
  if (result.powerSymbols?.length)
    lines.push(
      `Power symbols: ${result.powerSymbols.map((p: any) => `${p.reference} ${p.symbol}`).join(", ")}`,
    );
  const wires = (result.wires ?? []).map((w: any) => `${at(w.start)}-${at(w.end)}`);
  lines.push(`Wires (${wires.length}): ${wires.join(", ") || "none"}`);
  return lines;
}

const SIDE_ORDER = ["left", "right", "top", "bottom"];

/** A library symbol's pins by side, stating the type once per run of equal ones. */
export function symbolPinLines(pins: any[]): string[] {
  const lines = [`Pins (${pins.length}), by side at rotation 0:`];
  for (const side of SIDE_ORDER) {
    const own = pins.filter((p) => (p.side ?? "left") === side);
    if (!own.length) continue;
    const byType = new Map<string, string[]>();
    for (const p of own) {
      const label = p.name && p.name !== "~" && p.name !== p.number ? ` ${p.name}` : "";
      byType.set(p.type, [...(byType.get(p.type) ?? []), `${p.number}${label}`]);
    }
    const text = [...byType].map(([type, list]) => `${type}: ${list.join(", ")}`).join("; ");
    lines.push(`  ${side}: ${text}`);
  }
  return lines;
}
