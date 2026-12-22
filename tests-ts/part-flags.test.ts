import { describe, expect, it } from "vitest";
import { z } from "zod";
import { registerComponentTools } from "../src/tools/component.js";
import { registerSchematicTools } from "../src/tools/schematic.js";

type Tool = { schema: z.ZodRawShape; run: (args: any) => Promise<any> };

function tool(register: (server: any, call: any) => void, name: string, answer: object) {
  const calls: Array<[string, any]> = [];
  const tools: Record<string, Tool> = {};
  const server = {
    tool: (n: string, _description: string, schema: z.ZodRawShape, run: Tool["run"]) => {
      tools[n] = { schema, run };
    },
  };
  register(server, async (command: string, params: any) => {
    calls.push([command, params]);
    return answer;
  });
  const run = async (args: object) => {
    const parsed = z.object(tools[name].schema).parse(args);
    return (await tools[name].run(parsed)).content[0].text as string;
  };
  return { calls, run };
}

describe("a part's flags", () => {
  it("are passed on by edit_schematic_component and named in its answer", async () => {
    const { calls, run } = tool(registerSchematicTools, "edit_schematic_component", {
      success: true,
      updated: { flags: { dnp: true, inPosFiles: false } },
    });
    const args = { schematicPath: "s.kicad_sch", reference: "C3", dnp: true, inPosFiles: false };
    expect(await run(args)).toBe("Successfully updated C3: dnp=true; inPosFiles=false");
    expect(calls).toEqual([["edit_schematic_component", args]]);
  });

  it("must be true or false", async () => {
    const { run } = tool(registerSchematicTools, "edit_schematic_component", {});
    for (const flag of ["dnp", "inBom", "onBoard", "inPosFiles", "excludeFromSim"]) {
      const args = { schematicPath: "s.kicad_sch", reference: "C3", [flag]: "yes" };
      await expect(run(args)).rejects.toThrow(flag);
    }
  });

  it("are shown by get_schematic_component", async () => {
    const { run } = tool(registerSchematicTools, "get_schematic_component", {
      success: true,
      reference: "C3",
      position: { x: 1, y: 2, angle: 0 },
      fields: {},
      flags: { inBom: false, onBoard: true, dnp: true },
    });
    const text = await run({ schematicPath: "s.kicad_sch", reference: "C3" });
    // onBoard=true is KiCad's default: only what differs is worth a word.
    expect(text).toContain("\nFlags: inBom=false, dnp=true");
    expect(text).not.toContain("onBoard");
  });
});

it("set_footprint_type can change a flag without naming the type", async () => {
  const { calls, run } = tool(registerComponentTools, "set_footprint_type", { success: true });
  await run({ reference: "J1", exclude_from_bom: true });
  expect(JSON.parse(JSON.stringify(calls))).toEqual([
    ["set_footprint_type", { reference: "J1", exclude_from_bom: true }],
  ]);
});
