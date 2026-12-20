import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";

type Call = (name: string, args: Record<string, unknown>) => Promise<unknown>;

function respond(result: unknown) {
  return { content: [{ type: "text" as const, text: JSON.stringify(result, null, 2) }] };
}

export function registerNetclassTools(server: McpServer, callKicadScript: Function) {
  const call = callKicadScript as Call;

  server.tool(
    "list_netclasses",
    "List netclass definitions and pattern memberships from a project's .kicad_pro " +
      "(net_settings.classes / netclass_patterns). Read-only; parses project JSON only, no board/DRC " +
      "parsing. Accepts a project directory or a .kicad_pro file.",
    { projectPath: z.string() },
    async (args) => respond(await call("list_netclasses", args)),
  );

  server.tool(
    "set_netclass",
    "Create or update a netclass definition in the project's .kicad_pro. properties accepts " +
      "clearanceMm, trackWidthMm, viaDiameterMm, viaDrillMm, microviaDiameterMm, microviaDrillMm, " +
      "diffPairWidthMm, diffPairGapMm (finite numbers >0) and priority (integer >=0). Unspecified " +
      "fields are left untouched; new classes carry only the name and provided fields. Atomic JSON edit; " +
      "refuses unparseable project files.",
    {
      projectPath: z.string(),
      name: z.string(),
      properties: z
        .record(z.unknown())
        .describe(
          "Allowed keys: clearanceMm, trackWidthMm, viaDiameterMm, viaDrillMm, " +
            "microviaDiameterMm, microviaDrillMm, diffPairWidthMm, diffPairGapMm, priority",
        ),
    },
    async (args) => respond(await call("set_netclass", args)),
  );

  server.tool(
    "set_netclass_pattern",
    "Add or remove an exact netclass membership pattern in net_settings.netclass_patterns of the " +
      "project's .kicad_pro. Patterns support KiCad wildcards * and ?. Add validates the netclass exists " +
      "and appends at the end (pattern order matters); a duplicate assigned to the same class is an " +
      "idempotent success, a duplicate assigned to another class fails as a conflict. remove=true removes " +
      "the exact pair (missing pair fails with removed:0). Atomic JSON edit.",
    {
      projectPath: z.string(),
      netClass: z.string(),
      pattern: z.string(),
      remove: z.boolean().optional().describe("Default false"),
    },
    async (args) => respond(await call("set_netclass_pattern", args)),
  );

  server.tool(
    "audit_netclass_coverage",
    "Audit netclass coverage from a project's .kicad_pro, optionally against real board nets parsed " +
      "from boardPath: per-class nets, unassigned nets falling to Default (first 50), patterns matching " +
      "no nets, classes with no patterns/assignments, duplicate exact patterns across classes, and nets " +
      "matching multiple patterns (first-match precedence). Verdict ok/issues/INCOMPLETE (board unreadable). " +
      "Read-only; includes a coverage note describing precedence/matching assumptions.",
    {
      projectPath: z.string(),
      boardPath: z.string().optional(),
    },
    async (args) => respond(await call("audit_netclass_coverage", args)),
  );
}
