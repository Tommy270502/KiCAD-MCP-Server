import { z } from "zod";

/**
 * A position argument of a schematic tool: `[x, y]` or `{x, y}` in mm. The
 * backend reads both through `utils/points.py`, so every tool takes either.
 * (A z.tuple would need `prefixItems`, which some clients reject.)
 */
export const pointSchema = z.union([
  z.array(z.number()).length(2),
  z.object({ x: z.number(), y: z.number() }),
]);
