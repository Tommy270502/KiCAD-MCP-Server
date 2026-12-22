import { expect, it } from "vitest";
import { z } from "zod";
import { registerSchematicBatchTools } from "../src/tools/schematic-batch.js";
import { registerSchematicTools } from "../src/tools/schematic.js";

const warning = "pin R9/1 at [101.6, 81.28] lies on a wire but is not connected to it";

async function answer(register: (server: any, call: any) => void, name: string, args: object) {
  let text = "";
  const server = {
    tool: (n: string, _d: string, schema: z.ZodRawShape, run: (a: any) => Promise<any>) => {
      if (n === name)
        (server as any).run = async () => {
          text = (await run(z.object(schema).parse(args))).content[0].text;
        };
    },
  };
  register(server, async () => ({
    success: true,
    component_reference: "R9",
    added_count: 1,
    error_count: 0,
    warnings: [warning],
  }));
  await (server as any).run();
  return text;
}

it("a part placed on a wire is reported with its open pins", async () => {
  const text = await answer(registerSchematicTools, "add_schematic_component", {
    schematicPath: "s.kicad_sch",
    symbol: "Device:R",
    reference: "R9",
  });
  expect(text).toContain("Successfully added R9 (Device:R) to schematic");
  expect(text).toContain(warning);
});

it("so is one placed in a batch", async () => {
  const text = await answer(registerSchematicBatchTools, "batch_add_components", {
    schematicPath: "s.kicad_sch",
    components: [{ symbol: "Device:R", reference: "R9" }],
  });
  expect(text).toContain("Added 1 component(s), 0 error(s).");
  expect(text).toContain(warning);
});
