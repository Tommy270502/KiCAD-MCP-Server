import { expect, it } from "vitest";
import { registerBoardTools } from "../src/tools/board.js";

// What import_svg_logo tells the caller about a finished import.
async function answer(result: object): Promise<string> {
  let run: (args: object) => Promise<{ content: Array<{ text: string }> }> = async () => ({
    content: [],
  });
  const server = {
    tool: (name: string, _description: string, _schema: object, handler: typeof run) => {
      if (name === "import_svg_logo") run = handler;
    },
  };
  registerBoardTools(server as never, async () => result);
  return (await run({})).content[0].text;
}

const DONE = {
  success: true,
  message: "Imported 6 polygon(s).",
  polygon_count: 6,
  logo_width_mm: 20,
  logo_height_mm: 5,
  layer: "F.Cu",
};

it("names the holes it kept open and passes warnings on", async () => {
  const text = await answer({ ...DONE, hole_count: 3, warnings: ["2 shapes drawn as lines"] });
  expect(text).toContain("Holes kept open: 3");
  expect(text).toContain("Warning: 2 shapes drawn as lines");
});

it("says nothing about warnings when there are none", async () => {
  expect(await answer({ ...DONE, hole_count: 0, warnings: [] })).not.toContain("Warning");
});
