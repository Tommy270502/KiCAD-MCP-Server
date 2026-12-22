import { expect, it } from "vitest";
import { z } from "zod";
import { registerBoardTools } from "../src/tools/board.js";
import { registerDesignRuleTools } from "../src/tools/design-rules.js";
import { registerRoutingTools } from "../src/tools/routing.js";
import { registerSymbolCreatorTools } from "../src/tools/symbol-creator.js";

// Settings the Python side has long understood must also be in the tool's
// schema: the server drops every argument the schema does not name.
async function sent(register: (server: any, call: any) => void, name: string, args: object) {
  const calls: Array<[string, unknown]> = [];
  let run = async (_args: object): Promise<unknown> => undefined;
  let schema: z.ZodRawShape = {};
  const server = {
    tool: (n: string, _d: string, s: z.ZodRawShape, handler: typeof run) => {
      if (n === name) [schema, run] = [s, handler];
    },
  };
  register(server, async (command: string, params: unknown) => {
    calls.push([command, JSON.parse(JSON.stringify(params))]);
    return { success: true };
  });
  await run(z.object(schema).parse(args));
  return calls;
}

it("add_via takes a size and a drill", async () => {
  const args = { position: { x: 1, y: 2 }, net: "GND", size: 0.6, drill: 0.3 };
  expect(await sent(registerRoutingTools, "add_via", args)).toEqual([["add_via", args]]);
});

it("add_zone takes a priority", async () => {
  const args = { layer: "F.Cu", net: "GND", points: [{ x: 0, y: 0 }], unit: "mm", priority: 2 };
  const [[command, params]] = await sent(registerBoardTools, "add_zone", args);
  expect(command).toBe("add_copper_pour");
  expect(params).toMatchObject({ net: "GND", priority: 2 });
});

it("set_design_rules takes the edge, hole and trace bend limits", async () => {
  const args = {
    copperEdgeClearance: 0.3,
    edgeClearanceByNet: { EDGE: 0.2 },
    holeClearance: 0.2,
    holeToHoleMin: 0.45,
    maxTraceBend: 45,
  };
  expect(await sent(registerDesignRuleTools, "set_design_rules", args)).toEqual([
    ["set_design_rules", args],
  ]);
});

it("create_symbol can hide or move pin names", async () => {
  const args = {
    libraryPath: "x.kicad_sym",
    name: "ANT",
    hidePinNames: true,
    hidePinNumbers: false,
    pinNameOffset: 0.254,
  };
  expect(await sent(registerSymbolCreatorTools, "create_symbol", args)).toEqual([
    ["create_symbol", args],
  ]);
});
