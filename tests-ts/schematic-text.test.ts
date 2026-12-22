import { describe, expect, it } from "vitest";
import { registerSchematicBatchTools } from "../src/tools/schematic-batch.js";
import { registerSchematicTools } from "../src/tools/schematic.js";
import { at, num, partLines, type PinReport } from "../src/tools/schematic-text.js";

type Reply = { content: { text: string }[]; isError?: boolean };

/** The reply of one tool to a given backend answer. */
async function reply(
  register: (server: never, call: never) => void,
  tool: string,
  answer: unknown,
  args: unknown = {},
): Promise<Reply> {
  const handlers = new Map<string, (args: unknown) => Promise<Reply>>();
  const server = {
    tool: (name: string, ...rest: unknown[]) => handlers.set(name, rest.at(-1) as never),
  };
  register(server as never, (async () => answer) as never);
  return handlers.get(tool)!(args);
}

const pin = (number: string, x: number, y: number, side: PinReport["side"], more = {}) => ({
  number,
  x,
  y,
  side,
  ...more,
});

describe("numbers and points", () => {
  it("drops float noise", () => {
    expect(num(50.800000000000004)).toBe("50.8");
    expect(at({ x: 1, y: 2.54 })).toBe("(1, 2.54)");
    expect(at([1, 2.54])).toBe("(1, 2.54)");
  });
});

describe("part report", () => {
  const position = { x: 50.8, y: 50.8 };

  it("tells a two-pin part on one line", () => {
    const part = {
      reference: "R1",
      symbol: "Device:R",
      position,
      requested: { x: 51, y: 51 },
      rotation: 90,
      pins: [pin("1", 46.99, 50.8, "left"), pin("2", 54.61, 50.8, "right", { name: "~" })],
    };
    expect(partLines(part)).toEqual([
      "R1 Device:R at (50.8, 50.8) rot 90, snapped from (51, 51): " +
        "1 (46.99, 50.8) left, 2 (54.61, 50.8) right",
    ]);
  });

  it("groups a chip's pins by side, in drawing order, stacked pins together", () => {
    const part = {
      reference: "U1",
      symbol: "demo:CHIP",
      position,
      pins: [
        pin("2", 40.64, 53.34, "left", { name: "EN", net: null }),
        pin("1", 40.64, 48.26, "left", { name: "VIN", net: "+5V" }),
        pin("3", 60.96, 48.26, "right", { name: "OUT", net: null, noConnect: true }),
        pin("4", 50.8, 60.96, "bottom", { name: "GND", net: "GND" }),
        pin("9", 50.8, 60.96, "bottom", { name: "GND", net: "GND" }),
      ],
    };
    expect(partLines(part)).toEqual([
      "U1 demo:CHIP at (50.8, 50.8) rot 0",
      "  left x=40.64: 1 VIN y=48.26 = +5V, 2 EN y=53.34 open",
      "  right x=60.96: 3 OUT y=48.26 nc",
      "  bottom y=60.96: 4+9 GND x=50.8 = GND",
    ]);
  });

  it("keeps a 57-pin module under 1800 characters", () => {
    const pins = Array.from({ length: 57 }, (_, i) =>
      pin(
        String(i + 1),
        i < 29 ? 116.84 : 157.48,
        60.96 + (i % 29) * 2.54,
        i < 29 ? "left" : "right",
        {
          name: `GPIO${i}`,
        },
      ),
    );
    const text = partLines({ reference: "U1", symbol: "demo:MODULE", position, pins }).join("\n");
    expect(text).toContain("57 GPIO56 y=");
    expect(text.length).toBeLessThan(1800);
  });
});

describe("batch_add_components reply", () => {
  it("gives position and pins of every part and the area used", async () => {
    const r = await reply(registerSchematicBatchTools as never, "batch_add_components", {
      success: false,
      added_count: 1,
      error_count: 1,
      added: [{ reference: "R1", footprint_warning: "Footprint 'x' was not found" }],
      parts: [
        {
          reference: "R1",
          symbol: "Device:R",
          position: { x: 50.8, y: 50.8 },
          requested: { x: 50.8, y: 50.8 },
          rotation: 0,
          pins: [pin("1", 50.8, 46.99, "top"), pin("2", 50.8, 54.61, "bottom")],
        },
      ],
      errors: [{ reference: "R2", symbol: "R", error: "symbol must be 'Library:SymbolName'" }],
      placement_bbox: { x_min: 49.53, y_min: 45.72, x_max: 52.07, y_max: 55.88 },
    });
    expect(r.content[0].text.split("\n")).toEqual([
      "Added 1 component(s), 1 error(s). Area used: (49.53, 45.72) to (52.07, 55.88)",
      "R1 Device:R at (50.8, 50.8) rot 0: 1 (50.8, 46.99) top, 2 (50.8, 54.61) bottom",
      "✗ R2 (R): symbol must be 'Library:SymbolName'",
      "⚠ R1: Footprint 'x' was not found",
    ]);
    expect(r.isError).toBeUndefined();
  });

  it("is an error when nothing was added", async () => {
    const r = await reply(registerSchematicBatchTools as never, "batch_add_components", {
      success: false,
      added_count: 0,
      error_count: 1,
      added: [],
      errors: [{ reference: "R2", symbol: "R", error: "bad" }],
    });
    expect(r.isError).toBe(true);
  });
});

describe("part lookups", () => {
  const args = { schematicPath: "s.kicad_sch", references: ["R1", "R9"] };

  it("get_schematic_pin_locations names nets, and parts it did not find", async () => {
    const r = await reply(
      registerSchematicTools as never,
      "get_schematic_pin_locations",
      {
        success: true,
        parts: [
          {
            reference: "R1",
            symbol: "Device:R",
            position: { x: 50.8, y: 50.8 },
            pins: [
              pin("1", 50.8, 46.99, "top", { net: "+3V3" }),
              pin("2", 50.8, 54.61, "bottom", { net: null }),
            ],
          },
        ],
        missing: "R9 not found. Parts on demo.kicad_sch: R1",
      },
      args,
    );
    expect(r.content[0].text.split("\n")).toEqual([
      "R1 Device:R at (50.8, 50.8) rot 0: 1 (50.8, 46.99) top = +3V3, 2 (50.8, 54.61) bottom open",
      "⚠ R9 not found. Parts on demo.kicad_sch: R1",
    ]);
  });

  it("get_schematic_component gives no coordinates of hidden fields", async () => {
    const r = await reply(
      registerSchematicTools as never,
      "get_schematic_component",
      {
        success: true,
        components: [
          {
            reference: "R1",
            symbol: "Device:R",
            position: { x: 50.8, y: 50.8, angle: 0 },
            fields: {
              Value: { value: "10k", x: 53.34, y: 50.8, angle: 0 },
              MPN: { value: "ABC", x: 1, y: 2, angle: 0, hidden: true },
              Footprint: { value: "", x: 1, y: 2, angle: 0, hidden: true },
            },
          },
        ],
      },
      args,
    );
    expect(r.content[0].text).toBe(
      "R1 Device:R at (50.8, 50.8) rot 0\n  Value: 10k (53.34, 50.8)\n  MPN: ABC\n  Footprint: none set",
    );
  });
});

describe("run_erc reply", () => {
  it("counts first, then every group in full", async () => {
    const where = ["U1: " + Array.from({ length: 40 }, (_, i) => `${i} IO${i}`).join(", "), "R1.2"];
    const r = await reply(
      registerSchematicTools as never,
      "run_erc",
      {
        success: true,
        summary: { total: 42, by_severity: { error: 41, warning: 1, info: 0 } },
        checkedFile: "/tmp/demo.kicad_sch",
        isSubSheet: true,
        groups: [
          {
            type: "pin_not_connected",
            severity: "error",
            sheet: "/",
            count: 41,
            message: "",
            where,
          },
          {
            type: "endpoint_off_grid",
            severity: "warning",
            sheet: "/Power/",
            count: 1,
            message: "Symbol pin or wire end off connection grid",
            where: ["Vertical Wire (5, 6)"],
          },
        ],
      },
      { schematicPath: "/tmp/power.kicad_sch" },
    );
    const lines = r.content[0].text.split("\n");
    expect(lines[0]).toBe("ERC of demo.kicad_sch: 41 errors, 1 warning");
    expect(lines[1]).toContain("power.kicad_sch is a sub-sheet");
    expect(lines[2]).toBe(`pin_not_connected (error) x41, sheet /: ${where.join("; ")}`);
    expect(lines[3]).toBe(
      "endpoint_off_grid (warning) x1, sheet /Power/: Symbol pin or wire end off connection grid: Vertical Wire (5, 6)",
    );
  });

  it("is an error when the check did not run", async () => {
    const r = await reply(registerSchematicTools as never, "run_erc", {
      success: false,
      message: "kicad-cli not found",
    });
    expect(r.isError).toBe(true);
  });
});
