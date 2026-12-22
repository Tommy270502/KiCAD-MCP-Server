/**
 * Schematic tools for KiCAD MCP server
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { reply } from "./plain-reply.js";

const movePoint = z.union([
  z.array(z.number()).length(2),
  z.object({ x: z.number(), y: z.number() }),
]);
import { pointSchema } from "./point.js";
import {
  at,
  componentLines,
  ercLines,
  netLines,
  netlistLines,
  partLines,
  pinList,
  textReply,
  wireLines,
  wireNetLines,
} from "./schematic-text.js";
import { syncReply } from "./board-text.js";

export function registerSchematicTools(server: McpServer, callKicadScript: Function) {
  // Create schematic tool
  server.tool(
    "create_schematic",
    "Create a new schematic",
    {
      name: z.string().describe("Schematic name"),
      path: z.string().optional().describe("Optional path"),
      paper: z
        .string()
        .optional()
        .describe("Paper size (default A4): A5-A0, A-E, USLetter, USLegal, USLedger"),
      portrait: z.boolean().optional().describe("Portrait orientation (default: landscape)"),
    },
    async (args: { name: string; path?: string; paper?: string; portrait?: boolean }) => {
      const result = await callKicadScript("create_schematic", args);
      return {
        content: [
          {
            type: "text",
            text: JSON.stringify(result, null, 2),
          },
        ],
      };
    },
  );

  // Add component to schematic
  server.tool(
    "add_schematic_component",
    "Add a component to the schematic. Symbol format is 'Library:SymbolName' (e.g., 'Device:R', 'EDA-MCP:ESP32-C3')",
    {
      schematicPath: z.string().describe("Path to the schematic file"),
      symbol: z
        .string()
        .describe("Symbol library:name reference (e.g., Device:R, EDA-MCP:ESP32-C3)"),
      reference: z
        .string()
        .optional()
        .describe(
          "Component reference (e.g., R1, U1). Required except for power symbols: " +
            'for power:GND, … omit it or pass "#PWR?" to use the next free #PWRnn ' +
            "in the project (power:PWR_FLAG gets the next free #FLGnn). A non-power " +
            "symbol placed without a reference is an error.",
        ),
      value: z.string().optional().describe("Component value"),
      footprint: z
        .string()
        .optional()
        .describe("KiCAD footprint (e.g. Resistor_SMD:R_0603_1608Metric)"),
      position: pointSchema.optional().describe("Position on schematic"),
      unit: z
        .number()
        .int()
        .min(1)
        .optional()
        .describe("Unit number for multi-unit symbols (1=A, 2=B, 3=C, …). Defaults to 1."),
      angle: z
        .number()
        .optional()
        .describe(
          "Rotation angle in degrees (KiCad CCW). 0=vertical resistor, 90=horizontal. Defaults to 0.",
        ),
      mirrorY: z
        .boolean()
        .optional()
        .describe(
          "Mirror the symbol horizontally (flip left-right). Useful for transistors facing opposite direction.",
        ),
    },
    async (args: {
      schematicPath: string;
      symbol: string;
      reference?: string;
      value?: string;
      footprint?: string;
      position?: number[] | { x: number; y: number };
      unit?: number;
      angle?: number;
      mirrorY?: boolean;
    }) => {
      const placeAt = Array.isArray(args.position)
        ? { x: args.position[0], y: args.position[1] }
        : args.position;
      // Transform to what Python backend expects
      const [library, symbolName] = args.symbol.includes(":")
        ? args.symbol.split(":")
        : ["Device", args.symbol];

      const transformed = {
        schematicPath: args.schematicPath,
        component: {
          library,
          type: symbolName,
          reference: args.reference,
          value: args.value,
          footprint: args.footprint ?? "",
          // Python expects flat x, y not nested position
          x: placeAt?.x ?? 0,
          y: placeAt?.y ?? 0,
          unit: args.unit ?? 1,
          angle: args.angle ?? 0,
          mirrorY: args.mirrorY ?? false,
        },
      };

      const result = await callKicadScript("add_schematic_component", transformed);
      if (result.success) {
        // For a power symbol the backend may have picked the reference
        // (next free #PWRnn); report the one actually placed, not the
        // "#PWR?" the caller passed.
        const placed = result.component_reference ?? args.reference;
        return {
          content: [
            {
              type: "text",
              text: [
                `Successfully added ${placed} (${args.symbol}) to schematic`,
                ...(result.warnings ?? []).map((w: string) => `Warning: ${w}`),
              ].join("\n"),
            },
          ],
        };
      } else {
        return {
          content: [
            {
              type: "text",
              text: `Failed to add component: ${result.message || JSON.stringify(result)}`,
            },
          ],
          isError: true,
        };
      }
    },
  );

  // Delete component from schematic
  server.tool(
    "delete_schematic_component",
    'Delete parts from a schematic sheet, with the no-connect marks at their pins. Several in one call: references: ["R1", "C3"]. The reply names wires, labels and power symbols that now end in nothing; cleanup: true removes those too. All or nothing. For PCB footprints use delete_component.',
    {
      schematicPath: z.string().describe("Absolute path of the .kicad_sch"),
      reference: z.string().optional().describe("One part, e.g. R1"),
      references: z.array(z.string()).optional().describe("Several parts"),
      cleanup: z
        .boolean()
        .optional()
        .describe("Also remove the wires, labels and power symbols that then end in nothing"),
      deleteAttachedLabels: z
        .boolean()
        .optional()
        .describe("Only remove labels sitting directly on the deleted pins"),
      unit: z
        .number()
        .int()
        .optional()
        .describe("Delete only this unit of a multi-unit part (1=A); default: all units"),
    },
    async (args: any) => reply(await callKicadScript("delete_schematic_component", args)),
  );

  // Edit component properties in schematic (footprint, value, reference, custom fields)
  server.tool(
    "edit_schematic_component",
    `Update properties of a placed symbol in a KiCAD schematic (.kicad_sch) in-place.

Use this tool to:
  • assign or update the footprint, value, or reference designator,
  • leave a part out: \`dnp\` (do not populate), \`inBom\`, \`inPosFiles\`, \`onBoard\`,
    or \`excludeFromSim\`. Never write "DNP" as the value: these flags are what KiCad's
    BOM, position files and board follow (run sync_schematic_to_board afterwards),
  • reposition field labels (Reference / Value text),
  • add, update, or remove ARBITRARY CUSTOM PROPERTIES used by BOM and sourcing
    workflows: MPN, Manufacturer, Manufacturer_PN, Distributor, DigiKey, DigiKey_PN,
    Mouser_PN, LCSC, JLCPCB_PN, Voltage, Tolerance, Power, Dielectric, etc.

Custom properties are first-class — they survive ERC, are exported by export_bom,
and are picked up by the JLCPCB / Digi-Key BOM tooling. Newly-added properties
default to hidden so they do not clutter the schematic canvas.

Multiple updates can be batched in a single call: pass any combination of
\`footprint\`, \`value\`, \`newReference\`, \`fieldPositions\`, \`properties\`,
\`removeProperties\`, and the flags together.

This is more efficient than delete + re-add because it preserves the component's
position and UUID. Operates on .kicad_sch files only — to modify a PCB footprint
use edit_component instead.`,
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      reference: z.string().describe("Current reference designator of the component (e.g. R1, U3)"),
      footprint: z
        .string()
        .optional()
        .describe("New KiCAD footprint string (e.g. Resistor_SMD:R_0603_1608Metric)"),
      value: z.string().optional().describe("New value string (e.g. 10k, 100nF)"),
      newReference: z
        .string()
        .optional()
        .describe("Rename the reference designator (e.g. R1 → R10)"),
      fieldPositions: z
        .record(
          z.object({
            x: z.number(),
            y: z.number(),
            angle: z.number().optional().default(0),
            justify: z
              .union([z.string(), z.array(z.string())])
              .optional()
              .describe(
                'Text justification: "left", "right", "center", "top", "bottom", or combined ' +
                  '"left top" / "right bottom". Array form ["left", "top"] is also accepted. ' +
                  'Omit to leave the existing justify unchanged. Pass "center" to reset to ' +
                  "the KiCad default (removes the justify directive).",
              ),
          }),
        )
        .optional()
        .describe(
          "Reposition field labels: map of field name to {x, y, angle, justify?} " +
            '(e.g. {"Reference": {"x": 12.5, "y": 17.0, "justify": "left"}})',
        ),
      properties: z
        .record(
          z.union([
            z.string(),
            z.object({
              value: z.string().describe("Property value to write"),
              x: z.number().optional().describe("Label X position in mm (default: component X)"),
              y: z.number().optional().describe("Label Y position in mm (default: component Y)"),
              angle: z.number().optional().describe("Label rotation in degrees (default: 0)"),
              hide: z
                .boolean()
                .optional()
                .describe(
                  "Whether to hide the property text on the schematic. Defaults to true for newly-created custom properties (BOM/sourcing data is normally hidden).",
                ),
              fontSize: z
                .number()
                .optional()
                .describe("Font size in mm for the label (default: 1.27)"),
            }),
          ]),
        )
        .optional()
        .describe(
          "Add or update component properties. Map of property name to either a string value (sensible defaults) " +
            "or a full spec object {value, x?, y?, angle?, hide?, fontSize?}. Use this to attach BOM and sourcing " +
            "metadata such as MPN, Manufacturer, Distributor, DigiKey, LCSC, JLCPCB_PN, Voltage, Tolerance, " +
            "Dielectric, Power, etc. Built-in fields (Reference, Value, Footprint, Datasheet) can also be set " +
            "this way but the dedicated parameters above are clearer. Example: " +
            '{"MPN": "RC0603FR-0710KL", "Manufacturer": "Yageo", "Tolerance": "1%"}',
        ),
      removeProperties: z
        .array(z.string())
        .optional()
        .describe(
          "List of custom property names to delete from this component. The built-in fields " +
            "Reference, Value, Footprint, and Datasheet cannot be removed (clear them by setting " +
            'value to "" instead). Example: ["OldMPN", "Distributor_PN"]',
        ),
      dnp: z
        .boolean()
        .optional()
        .describe("true = do not populate: the part stays in the design but nobody fits it"),
      inBom: z.boolean().optional().describe("false = leave the part out of the parts list"),
      onBoard: z.boolean().optional().describe("false = the part gets no footprint on the board"),
      inPosFiles: z
        .boolean()
        .optional()
        .describe(
          "false = leave the part out of the pick-and-place files (KiCad 10 sheets), " +
            "e.g. an antenna drawn as copper",
        ),
      excludeFromSim: z.boolean().optional().describe("true = the simulator ignores the part"),
    },
    async (args: {
      schematicPath: string;
      reference: string;
      footprint?: string;
      value?: string;
      newReference?: string;
      fieldPositions?: Record<
        string,
        { x: number; y: number; angle?: number; justify?: string | string[] }
      >;
      properties?: Record<
        string,
        | string
        | {
            value: string;
            x?: number;
            y?: number;
            angle?: number;
            hide?: boolean;
            fontSize?: number;
          }
      >;
      removeProperties?: string[];
      dnp?: boolean;
      inBom?: boolean;
      onBoard?: boolean;
      inPosFiles?: boolean;
      excludeFromSim?: boolean;
    }) => {
      // Normalise array-form justify (["left", "top"]) to the space-separated
      // string form ("left top") that the Python backend expects.
      if (args.fieldPositions) {
        for (const fieldName of Object.keys(args.fieldPositions)) {
          const pos = args.fieldPositions[fieldName];
          if (Array.isArray(pos.justify)) {
            pos.justify = (pos.justify as string[]).join(" ");
          }
        }
      }
      const result = await callKicadScript("edit_schematic_component", args);
      if (result.success) {
        const updated = result.updated ?? {};
        const summaryParts: string[] = [];
        const simpleKeys = ["footprint", "value", "reference"] as const;
        for (const k of simpleKeys) {
          if (updated[k] !== undefined) summaryParts.push(`${k}=${updated[k]}`);
        }
        if (updated.fieldPositions)
          summaryParts.push(`fieldPositions=${Object.keys(updated.fieldPositions).join(",")}`);
        if (updated.propertiesAdded)
          summaryParts.push(`added=${Object.keys(updated.propertiesAdded).join(",")}`);
        if (updated.propertiesUpdated)
          summaryParts.push(`updated=${Object.keys(updated.propertiesUpdated).join(",")}`);
        if (updated.propertiesRemoved)
          summaryParts.push(`removed=${updated.propertiesRemoved.join(",")}`);
        for (const [flag, value] of Object.entries(updated.flags ?? {}))
          summaryParts.push(`${flag}=${value}`);
        return {
          content: [
            {
              type: "text" as const,
              text: `Successfully updated ${args.reference}: ${summaryParts.join("; ") || "(no-op)"}`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text" as const,
            text: `Failed to edit component: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // ------------------------------------------------------------------
  // Single-property convenience tools (delegate to edit_schematic_component)
  // ------------------------------------------------------------------

  // Set a single custom property on a placed symbol
  server.tool(
    "set_schematic_component_property",
    `Add or update a single custom property on a placed schematic symbol.

This is a focused convenience wrapper around edit_schematic_component for the very
common case of attaching one BOM / sourcing field at a time. The property is
created if it does not already exist on the component.

Typical custom properties:
  • MPN, Manufacturer, Manufacturer_PN — manufacturer part number metadata
  • DigiKey, DigiKey_PN, Mouser_PN, LCSC, JLCPCB_PN — distributor part numbers
  • Voltage, Tolerance, Power, Dielectric, Temperature_Coefficient — passive parameters
  • Description, Notes — free-form documentation
  • Any custom field your BOM exporter expects.

These properties are written into the .kicad_sch file as standard KiCad property
records, are exported by export_bom, and are picked up by the JLCPCB and Digi-Key
sourcing tools. Newly-created properties default to hidden — set hide=false to
display the value on the schematic canvas.

For batch updates of multiple properties at once, use edit_schematic_component
with the \`properties\` parameter instead.`,
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      reference: z.string().describe("Reference designator of the component (e.g. R1, U3)"),
      name: z
        .string()
        .describe(
          "Property name (e.g. 'MPN', 'Manufacturer', 'DigiKey_PN', 'Voltage', 'Dielectric')",
        ),
      value: z.string().describe("Property value to write (use empty string to clear)"),
      x: z.number().optional().describe("Label X position in mm (default: component X)"),
      y: z.number().optional().describe("Label Y position in mm (default: component Y)"),
      angle: z.number().optional().describe("Label rotation in degrees (default: 0)"),
      hide: z
        .boolean()
        .optional()
        .describe(
          "Hide the property text on the schematic canvas. Defaults to true for newly-created custom properties.",
        ),
      fontSize: z.number().optional().describe("Font size in mm for the label (default: 1.27)"),
      justify: z
        .string()
        .optional()
        .describe(
          'Text justification for the property label. KiCad alignment keywords: "left", "right", ' +
            '"center", "top", "bottom", or combined e.g. "left top". Omit to leave unchanged. ' +
            'Pass "center" to reset to the KiCad default.',
        ),
    },
    async (args: {
      schematicPath: string;
      reference: string;
      name: string;
      value: string;
      x?: number;
      y?: number;
      angle?: number;
      hide?: boolean;
      fontSize?: number;
      justify?: string;
    }) => {
      const result = await callKicadScript("set_schematic_component_property", args);
      if (result.success) {
        const updated = result.updated ?? {};
        const action = updated.propertiesAdded?.[args.name] !== undefined ? "added" : "updated";
        return {
          content: [
            {
              type: "text" as const,
              text: `Successfully ${action} property ${args.name}="${args.value}" on ${args.reference}`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text" as const,
            text: `Failed to set property '${args.name}' on ${args.reference}: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // Remove a single custom property from a placed symbol
  server.tool(
    "remove_schematic_component_property",
    `Remove a single custom property from a placed schematic symbol.

Built-in fields (Reference, Value, Footprint, Datasheet) cannot be removed —
KiCad requires them on every symbol. To clear a built-in field, use
edit_schematic_component and set its value to an empty string.`,
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      reference: z.string().describe("Reference designator of the component (e.g. R1, U3)"),
      name: z
        .string()
        .describe("Custom property name to remove (e.g. 'MPN', 'Distributor_PN', 'OldField')"),
    },
    async (args: { schematicPath: string; reference: string; name: string }) => {
      const result = await callKicadScript("remove_schematic_component_property", args);
      if (result.success) {
        const removed = result.updated?.propertiesRemoved ?? [];
        if (removed.includes(args.name)) {
          return {
            content: [
              {
                type: "text" as const,
                text: `Successfully removed property '${args.name}' from ${args.reference}`,
              },
            ],
          };
        }
        return {
          content: [
            {
              type: "text" as const,
              text: `Property '${args.name}' was not present on ${args.reference} (no change made)`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text" as const,
            text: `Failed to remove property '${args.name}' from ${args.reference}: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // Get component properties and field positions from schematic
  server.tool(
    "get_schematic_component",
    "Position, fields and flags of one or more parts: every field with its value (Value, Footprint, " +
      "MPN, LCSC, ...), the label position of visible fields, and flags that are not KiCad's default " +
      '(e.g. dnp=true). Example: references: ["R1", "U2"]. For pins use get_schematic_pin_locations.',
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      reference: z.string().optional().describe("One part, e.g. R1"),
      references: z.array(z.string()).optional().describe("Several parts in one call"),
    },
    async (args: { schematicPath: string; reference?: string; references?: string[] }) => {
      const result = await callKicadScript("get_schematic_component", args);
      if (!result.success)
        return textReply(`Failed to get component: ${result.message || "Unknown error"}`, true);
      const lines = (result.components ?? [result]).flatMap(componentLines);
      if (result.missing) lines.push(`⚠ ${result.missing}`);
      return textReply(lines.join("\n"));
    },
  );

  // Draw one wire through coordinate waypoints
  server.tool(
    "add_schematic_wire",
    "Draw one wire through two or more points, e.g. waypoints: [[50.8,50.8],[63.5,50.8],[63.5,60.96]]. " +
      "Its two ends snap to the pin, label or sheet pin within snapTolerance. A pin on the way is " +
      "connected only if it is one of the points. The reply names what each end stands on and the nets " +
      "it is on now, and warns about a floating end, a pin passed over, a shorted part and joined nets. " +
      "For several wires use batch_add_wires.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      waypoints: z.array(pointSchema).min(2).describe("The wire's points in order, at least 2"),
      snapToPins: z.boolean().optional().describe("Snap the two ends (default true)"),
      snapTolerance: z.number().optional().describe("Largest snap distance in mm (default 1.0)"),
    },
    async (args: any) => {
      const result = await callKicadScript("add_schematic_wire", args);
      if (!result.success)
        return textReply(`Failed to add wire: ${result.message || "Unknown error"}`, true);
      return textReply(wireLines(result).join("\n"));
    },
  );

  // Draw many wires in one write
  server.tool(
    "batch_add_wires",
    "Draw many wires in one call, all or none, e.g. wires: [[[50.8,50.8],[63.5,50.8]], [[63.5,50.8],[63.5,60.96]]]. " +
      "Each wire is a list of points and works like add_schematic_wire: ends snap, wires may end on each " +
      "other, and the reply has one line per wire with what its ends stand on, the resulting nets, and the " +
      "same warnings.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      wires: z.array(z.array(pointSchema).min(2)).min(1).describe("One list of points per wire"),
      snapToPins: z.boolean().optional().describe("Snap the ends (default true)"),
      snapTolerance: z.number().optional().describe("Largest snap distance in mm (default 1.0)"),
    },
    async (args: any) => {
      const result = await callKicadScript("batch_add_wires", args);
      if (!result.success)
        return textReply(`Failed to add wires: ${result.message || "Unknown error"}`, true);
      return textReply(wireLines(result).join("\n"));
    },
  );

  // Add net label
  server.tool(
    "add_schematic_net_label",
    "Add a net label to the schematic. " +
      "PREFERRED: supply componentRef + pinNumber to snap the label to the exact pin endpoint — " +
      "this guarantees an electrical connection. " +
      "Alternatively supply position [x, y], but the coordinates must match the pin endpoint exactly " +
      "(even a 0.01 mm offset breaks the connection). " +
      "The response includes actual_position (coordinates actually used) and snapped_to_pin " +
      "(present when a pin reference was resolved).",
    {
      schematicPath: z.string().describe("Path to the schematic file"),
      netName: z.string().describe("Name of the net (e.g., VCC, GND, SIGNAL_1)"),
      position: pointSchema
        .optional()
        .describe(
          "Position for the label in mm, as [x, y] or {x, y}. Required when componentRef/pinNumber are not given.",
        ),
      componentRef: z
        .string()
        .optional()
        .describe("Component reference to snap label to (e.g. U1, R1). Use with pinNumber."),
      pinNumber: z
        .union([z.string(), z.number()])
        .optional()
        .describe(
          "Pin number or name on componentRef to snap label to (e.g. '1', 'GND'). Use with componentRef.",
        ),
      labelType: z
        .enum(["label", "global_label", "hierarchical_label"])
        .optional()
        .describe("Label type (default: label)"),
      orientation: z
        .number()
        .optional()
        .describe(
          "Rotation angle 0/90/180/270. Omit it when snapping to a pin: the label " +
            "is then oriented along the pin's outward direction so the text runs " +
            "away from the symbol body instead of over it. Defaults to 0 otherwise.",
        ),
    },
    async (args: {
      schematicPath: string;
      netName: string;
      position?: number[] | { x: number; y: number };
      componentRef?: string;
      pinNumber?: string | number;
      labelType?: string;
      orientation?: number;
    }) => {
      const result = await callKicadScript("add_schematic_net_label", args);
      if (result.success) {
        return {
          content: [
            {
              type: "text",
              text: JSON.stringify(result, null, 2),
            },
          ],
        };
      } else {
        return {
          content: [
            {
              type: "text",
              text: `Failed to add net label: ${result.message || "Unknown error"}`,
            },
          ],
          isError: true,
        };
      }
    },
  );

  // Add no-connect flag
  server.tool(
    "add_no_connect",
    "Add a no-connect flag (X marker) to a pin that is intentionally left unconnected. " +
      "This suppresses ERC 'Pin not connected' errors for unused pins. " +
      "PREFERRED: supply componentRef + pinNumber to snap to the exact pin endpoint. " +
      "Alternatively supply position [x, y] in mm matching the pin endpoint exactly.",
    {
      schematicPath: z.string().describe("Path to the schematic file"),
      position: pointSchema
        .optional()
        .describe("Position [x, y] in mm. Required when componentRef/pinNumber are not given."),
      componentRef: z
        .string()
        .optional()
        .describe("Component reference to snap to (e.g. U1, R1). Use with pinNumber."),
      pinNumber: z
        .union([z.string(), z.number()])
        .optional()
        .describe("Pin number or name on componentRef (e.g. '1', 'GND'). Use with componentRef."),
    },
    async (args: {
      schematicPath: string;
      position?: number[] | { x: number; y: number };
      componentRef?: string;
      pinNumber?: string | number;
    }) => {
      const result = await callKicadScript("add_no_connect", args);
      if (result.success) {
        return {
          content: [{ type: "text", text: JSON.stringify(result, null, 2) }],
        };
      } else {
        return {
          content: [
            {
              type: "text",
              text: `Failed to add no-connect: ${result.message || "Unknown error"}`,
            },
          ],
          isError: true,
        };
      }
    },
  );

  // Connect pin to net
  server.tool(
    "connect_to_net",
    "Connect a component pin to a named net by adding a wire stub and net label at the exact pin endpoint. " +
      "The response includes pin_location (exact pin coords), label_location (where the label was placed), " +
      "and wire_stub (the wire segment added) so you can confirm the placement. " +
      "The stub ends on what already names the net in the project: a global label, a power symbol " +
      "of the same kind (label_type power_symbol, with its reference), or else a local label.",
    {
      schematicPath: z.string().describe("Path to the schematic file"),
      componentRef: z.string().describe("Component reference (e.g., U1, R1)"),
      pinName: z.string().describe("Pin name/number to connect"),
      netName: z.string().describe("Name of the net to connect to"),
    },
    async (args: {
      schematicPath: string;
      componentRef: string;
      pinName: string;
      netName: string;
    }) => {
      const result = await callKicadScript("connect_to_net", args);
      if (result.success) {
        return {
          content: [
            {
              type: "text",
              text: JSON.stringify(result, null, 2),
            },
          ],
        };
      } else {
        return {
          content: [
            {
              type: "text",
              text: `Failed to connect to net: ${result.message || "Unknown error"}`,
            },
          ],
          isError: true,
        };
      }
    },
  );

  // Get net connections
  server.tool(
    "get_net_connections",
    "All pins on a net, by its label or supply name (VOUT, GND) or by the name KiCad gives it on the board " +
      "(/VOUT, /Sheet/EN, Net-(D1-A)). An error when no pin is on a net of that name.",
    {
      schematicPath: z.string().describe("Path to the schematic file"),
      netName: z.string().describe("Name of the net to query"),
    },
    async (args: { schematicPath: string; netName: string }) => {
      const result = await callKicadScript("get_net_connections", args);
      if (!result.success || !result.connections)
        return textReply(
          `Failed to get net connections: ${result.message || "Unknown error"}`,
          true,
        );
      return textReply(`${args.netName}: ${pinList(result.connections)}`);
    },
  );

  // Get wire connections
  server.tool(
    "get_wire_connections",
    "Returns the net name and all wires and component pins connected at a given point. " +
      "Accepts either a component reference + pin number (e.g. reference='U1', pin='3') " +
      "or a schematic coordinate (x, y in mm). " +
      "A net without a label or power symbol gets KiCad's own name, marked as unnamed. " +
      "The query point must be at a wire endpoint or junction — midpoints are not matched. " +
      "Use get_schematic_pin_locations or list_schematic_wires to obtain exact endpoint coordinates.",
    {
      schematicPath: z.string().describe("Path to the schematic file"),
      reference: z
        .string()
        .optional()
        .describe("Component reference (e.g. U1, R1). Pair with pin."),
      pin: z
        .string()
        .optional()
        .describe("Pin number or name (e.g. '3', 'SDA'). Pair with reference."),
      x: z.number().optional().describe("X coordinate of a wire endpoint in mm. Pair with y."),
      y: z.number().optional().describe("Y coordinate of a wire endpoint in mm. Pair with x."),
    },
    async (args: any) => {
      const result = await callKicadScript("get_wire_connections", args);
      if (!result.success)
        return textReply(
          `Failed to get wire connections: ${result.message || "Unknown error"}`,
          true,
        );
      return textReply(wireNetLines(result).join("\n"));
    },
  );

  // Get pin locations for a schematic component
  server.tool(
    "get_schematic_pin_locations",
    "Every pin of one or more parts: number, name, exact position, the side of the body it leaves, and the net " +
      'it is on ("= NET"), "open", or "nc" (no-connect mark). Example: references: ["U1", "R1"]. ' +
      "Not needed right after batch_add_components, whose reply has the same list.",
    {
      schematicPath: z.string().describe("Path to the schematic file"),
      reference: z.string().optional().describe("One part, e.g. U1"),
      references: z.array(z.string()).optional().describe("Several parts in one call"),
    },
    async (args: { schematicPath: string; reference?: string; references?: string[] }) => {
      const result = await callKicadScript("get_schematic_pin_locations", args);
      if (!result.success)
        return textReply(`Failed to get pin locations: ${result.message || "Unknown error"}`, true);
      const lines = (result.parts ?? []).flatMap(partLines);
      if (result.missing) lines.push(`⚠ ${result.missing}`);
      if (result.netsMissing) lines.push(`Nets not shown: ${result.netsMissing}`);
      return textReply(lines.join("\n"));
    },
  );

  // Connect all pins of source connector to matching pins of target connector (passthrough)
  server.tool(
    "connect_passthrough",
    "Connects all pins of a source connector (e.g. J1) to matching pins of a target connector (e.g. J2) via shared net labels — pin N gets net '{netPrefix}_{N}'. Use this for FFC/ribbon cable passthrough adapters instead of calling connect_to_net for every pin.",
    {
      schematicPath: z.string().describe("Path to the schematic file"),
      sourceRef: z.string().describe("Source connector reference (e.g. J1)"),
      targetRef: z.string().describe("Target connector reference (e.g. J2)"),
      netPrefix: z
        .string()
        .optional()
        .describe("Net name prefix, e.g. 'CSI' → CSI_1, CSI_2 (default: PIN)"),
      pinOffset: z
        .number()
        .optional()
        .describe("Add to pin number when building net name (default: 0)"),
    },
    async (args: {
      schematicPath: string;
      sourceRef: string;
      targetRef: string;
      netPrefix?: string;
      pinOffset?: number;
    }) => {
      const result = await callKicadScript("connect_passthrough", args);
      if (result.success !== false || (result.connected && result.connected.length > 0)) {
        const lines: string[] = [];
        if (result.connected?.length)
          lines.push(
            `Connected (${result.connected.length}): ${result.connected.slice(0, 5).join(", ")}${result.connected.length > 5 ? " ..." : ""}`,
          );
        if (result.failed?.length)
          lines.push(`Failed (${result.failed.length}): ${result.failed.join(", ")}`);
        return {
          content: [{ type: "text", text: result.message + "\n" + lines.join("\n") }],
        };
      } else {
        return {
          content: [
            {
              type: "text",
              text: `Passthrough failed: ${result.message || "Unknown error"}`,
            },
          ],
        };
      }
    },
  );

  // List all components in schematic
  server.tool(
    "list_schematic_components",
    "List all components in a schematic with their references, values, positions, and pins. Essential for inspecting what's on the schematic before making edits.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      filter: z
        .object({
          libId: z.string().optional().describe("Filter by library ID (e.g., 'Device:R')"),
          referencePrefix: z
            .string()
            .optional()
            .describe("Filter by reference prefix (e.g., 'R', 'C', 'U')"),
        })
        .optional()
        .describe("Optional filters"),
    },
    async (args: {
      schematicPath: string;
      filter?: { libId?: string; referencePrefix?: string };
    }) => {
      const result = await callKicadScript("list_schematic_components", args);
      if (result.success) {
        const comps = result.components || [];
        if (comps.length === 0) {
          return {
            content: [{ type: "text", text: "No components found in schematic." }],
          };
        }
        const lines = comps.map(
          (c: any) =>
            `  ${c.reference}: ${c.libId} = "${c.value}" at (${c.position.x}, ${c.position.y}) rot=${c.rotation}°${c.pins ? ` [${c.pins.length} pins]` : ""}`,
        );
        return {
          content: [
            {
              type: "text",
              text: `Components (${comps.length}):\n${lines.join("\n")}`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text",
            text: `Failed to list components: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // List all nets in schematic
  server.tool(
    "list_schematic_nets",
    "Every net of the project with its pins, from KiCad's own netlist: one line per net, e.g. '+3V3: C1.1, U1.2'. " +
      "Unnamed nets and nets that cross sheets are included. Open pins and nets with one pin are at the " +
      "end. For a sub-sheet: the nets with a pin on it.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
    },
    async (args: { schematicPath: string }) => {
      const result = await callKicadScript("list_schematic_nets", args);
      if (!result.success)
        return textReply(`Failed to list nets: ${result.message || "Unknown error"}`, true);
      return textReply(netLines(result, args.schematicPath).join("\n"));
    },
  );

  // List all wires in schematic
  server.tool(
    "list_schematic_wires",
    "List all wires in the schematic with start/end coordinates.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
    },
    async (args: { schematicPath: string }) => {
      const result = await callKicadScript("list_schematic_wires", args);
      if (result.success) {
        const wires = result.wires || [];
        if (wires.length === 0) {
          return {
            content: [{ type: "text", text: "No wires found in schematic." }],
          };
        }
        const lines = wires.map(
          (w: any) => `  (${w.start.x}, ${w.start.y}) → (${w.end.x}, ${w.end.y})`,
        );
        return {
          content: [
            {
              type: "text",
              text: `Wires (${wires.length}):\n${lines.join("\n")}`,
            },
          ],
        };
      }
      return {
        content: [
          { type: "text", text: `Failed to list wires: ${result.message || "Unknown error"}` },
        ],
        isError: true,
      };
    },
  );

  // List all labels in schematic
  server.tool(
    "list_schematic_labels",
    "List all net labels, global labels, and power flags in the schematic. " +
      "Optionally filter by label name (netName) and/or label type (labelType).",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      netName: z
        .string()
        .optional()
        .describe(
          "Filter to labels whose name exactly matches this string (case-sensitive). Omit to return all labels.",
        ),
      labelType: z
        .enum(["net", "global", "power"])
        .optional()
        .describe(
          "Filter by label type. 'net' = local label, 'global' = global label, 'power' = power symbol. Omit to return all types.",
        ),
    },
    async (args: { schematicPath: string; netName?: string; labelType?: string }) => {
      const result = await callKicadScript("list_schematic_labels", args);
      if (result.success) {
        const labels = result.labels || [];
        if (labels.length === 0) {
          return {
            content: [{ type: "text", text: "No labels found in schematic." }],
          };
        }
        const lines = labels.map(
          (l: any) => `  [${l.type}] ${l.name} at (${l.position.x}, ${l.position.y})`,
        );
        return {
          content: [
            {
              type: "text",
              text: `Labels (${labels.length}):\n${lines.join("\n")}`,
            },
          ],
        };
      }
      return {
        content: [
          { type: "text", text: `Failed to list labels: ${result.message || "Unknown error"}` },
        ],
        isError: true,
      };
    },
  );

  // Move a placed symbol, dragging connected wires
  server.tool(
    "move_schematic_component",
    'Move parts on a schematic sheet and keep every connection: wires follow at right angles and never touch a foreign pin or wire. One part (reference + position), or several in one call: moves: [{"reference": "C1", "position": [101.6, 50.8]}, {"reference": "R2", "by": [0, 10.16]}]; wires between parts moved by the same amount stay as drawn. The netlist is checked; if a wire cannot follow, nothing changes and the reply says what is in the way.',
    {
      schematicPath: z.string().describe("Absolute path of the .kicad_sch"),
      reference: z.string().optional().describe("One part, e.g. R1"),
      position: movePoint.optional().describe("Its new position in mm, [x, y] or {x, y}"),
      unit: z
        .number()
        .int()
        .optional()
        .describe("Unit of a multi-unit part (1=A); default: the first one placed"),
      moves: z
        .array(
          z.object({
            reference: z.string(),
            position: movePoint.optional(),
            by: movePoint.optional(),
            unit: z.number().int().optional(),
          }),
        )
        .optional()
        .describe("Several parts, each with position or by [dx, dy]; by moves all units"),
      preserveWires: z
        .boolean()
        .optional()
        .describe("Default true; false moves only the symbols and leaves the wires"),
      dryRun: z.boolean().optional().describe("Only report"),
    },
    async (args: any) => reply(await callKicadScript("move_schematic_component", args)),
  );

  // Rotate schematic component
  server.tool(
    "rotate_schematic_component",
    "Rotate a placed symbol in the schematic. For a multi-unit part pass unit to say which placement to rotate.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      reference: z.string().describe("Reference designator (e.g., R1, U1)"),
      angle: z
        .number()
        .describe(
          "Absolute rotation in degrees (0, 90, 180, 270). This is the symbol's " +
            "final orientation, not a relative increment — passing 90 sets the " +
            "symbol to 90° regardless of its current angle (unlike KiCad's UI 'R' key).",
        ),
      mirror: z.enum(["x", "y"]).optional().describe("Optional mirror axis"),
      straightenWires: z
        .boolean()
        .optional()
        .describe("Square up wire bends that the rotation turned diagonal (default true)."),
      unit: z
        .number()
        .int()
        .optional()
        .describe(
          "Unit of a multi-unit part (1=A, 2=B, …). Every unit of a part shares one reference, so without this the tool acts on whichever placement comes first in the file. Omit for single-unit parts.",
        ),
    },
    async (args: {
      schematicPath: string;
      reference: string;
      angle: number;
      mirror?: "x" | "y";
      straightenWires?: boolean;
      unit?: number;
    }) => {
      const result = await callKicadScript("rotate_schematic_component", args);
      if (result.success) {
        const moved = result.wiresMoved ?? 0;
        const labels = result.labelsMoved ?? 0;
        const noConnects = result.noConnectsMoved ?? 0;
        const straightened = result.wiresStraightened ?? 0;
        return {
          content: [
            {
              type: "text",
              text:
                `Rotated ${args.reference}${args.unit ? ` unit ${args.unit}` : ""} to ${args.angle}°${args.mirror ? ` (mirrored ${args.mirror})` : ""}` +
                (moved > 0 ? `, ${moved} wire endpoint(s) updated` : "") +
                (labels > 0 ? `, ${labels} net label(s) moved to stay attached` : "") +
                (noConnects > 0 ? `, ${noConnects} no-connect flag(s) moved` : "") +
                (straightened > 0 ? `, ${straightened} wire bend(s) squared up` : ""),
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text",
            text: `Failed to rotate component: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // Annotate schematic
  server.tool(
    "annotate_schematic",
    "Assign reference designators to unannotated components (R? → R1, R2, ...). Must be called before tools that require known references. " +
      "Numbers are unique across the whole project, each use of a sheet that is placed more than once gets its own, " +
      "and the units of a multi-unit part share one.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
    },
    async (args: { schematicPath: string }) => {
      const result = await callKicadScript("annotate_schematic", args);
      if (result.success) {
        const annotated = result.annotated || [];
        if (annotated.length === 0) {
          return {
            content: [{ type: "text", text: "All components are already annotated." }],
          };
        }
        // A sheet used more than once gives the part a reference per use (#432).
        const lines = annotated.map((a: any) => {
          const others = (a.instances || []).slice(1).map((i: any) => i.reference);
          const note = others.length ? ` (other uses of the sheet: ${others.join(", ")})` : "";
          return `  ${a.oldReference} → ${a.newReference}${note}`;
        });
        return {
          content: [
            {
              type: "text",
              text: `Annotated ${annotated.length} component(s):\n${lines.join("\n")}`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text",
            text: `Failed to annotate: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // Delete wire from schematic
  server.tool(
    "delete_schematic_wire",
    "Delete one or more straight wires by their ends, all or none, e.g. wires: [[[50.8,50.8],[63.5,50.8]]]. " +
      "A wire with corners is given with all its points. A line that junctions split into pieces goes as a " +
      "whole. Ends must be within 0.5 mm; on a miss the reply lists the wires that are there.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      wires: z
        .array(z.array(pointSchema).min(2))
        .optional()
        .describe("The wires to delete, each a list of points"),
      start: pointSchema.optional().describe("One wire: its start"),
      end: pointSchema.optional().describe("One wire: its end"),
    },
    async (args: any) => {
      const result = await callKicadScript("delete_schematic_wire", args);
      if (!result.success)
        return textReply(`Failed to delete wire: ${result.message || "Unknown error"}`, true);
      const pieces: number[] = result.deleted ?? [1];
      const segments = pieces.reduce((sum, n) => sum + n, 0);
      const more = segments > pieces.length ? ` (${segments} segments)` : "";
      const what =
        pieces.length === 1 && args.start && args.end
          ? `wire from ${at(args.start)} to ${at(args.end)}`
          : `${pieces.length} wire(s)`;
      return textReply(`Deleted ${what}${more}`);
    },
  );

  // Delete net label from schematic
  server.tool(
    "delete_schematic_net_label",
    "Remove a net label from the schematic.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      netName: z.string().describe("Name of the net label to remove"),
      position: pointSchema
        .optional()
        .describe(
          "Position in mm, as [x, y] or {x, y}, to disambiguate if multiple labels share the name",
        ),
    },
    async (args: {
      schematicPath: string;
      netName: string;
      position?: number[] | { x: number; y: number };
    }) => {
      const result = await callKicadScript("delete_schematic_net_label", args);
      if (result.success) {
        return {
          content: [
            {
              type: "text",
              text: `Deleted net label '${args.netName}'`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text",
            text: `Failed to delete label: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // Move net label to a new position in the schematic
  server.tool(
    "move_schematic_net_label",
    "Move a net label (local, global, or hierarchical) to a new position in the schematic. Use currentPosition to disambiguate when multiple labels share the same name.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      netName: z.string().describe("Name of the net label to move"),
      newPosition: pointSchema.describe("Target position in mm"),
      currentPosition: pointSchema
        .optional()
        .describe("Current position to disambiguate when multiple labels share the same name"),
      labelType: z
        .enum(["label", "global_label", "hierarchical_label"])
        .optional()
        .describe("Restrict search to a specific label type"),
    },
    async (args: {
      schematicPath: string;
      netName: string;
      newPosition: number[] | { x: number; y: number };
      currentPosition?: number[] | { x: number; y: number };
      labelType?: "label" | "global_label" | "hierarchical_label";
    }) => {
      const result = await callKicadScript("move_schematic_net_label", args);
      if (result.success) {
        return {
          content: [
            {
              type: "text",
              text: `Moved net label '${args.netName}' from (${result.oldPosition?.x}, ${result.oldPosition?.y}) to (${result.newPosition?.x}, ${result.newPosition?.y})`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text",
            text: `Failed to move label: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // Export schematic to SVG
  server.tool(
    "export_schematic_svg",
    "Export schematic to SVG format using kicad-cli.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      outputPath: z.string().describe("Output SVG file path"),
      blackAndWhite: z.boolean().optional().describe("Export in black and white"),
    },
    async (args: { schematicPath: string; outputPath: string; blackAndWhite?: boolean }) => {
      const result = await callKicadScript("export_schematic_svg", args);
      if (result.success) {
        return {
          content: [
            {
              type: "text",
              text: `Exported schematic SVG to ${result.file?.path || args.outputPath}`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text",
            text: `Failed to export SVG: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // Export schematic to PDF
  server.tool(
    "export_schematic_pdf",
    "Export schematic to PDF format using kicad-cli.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      outputPath: z.string().describe("Output PDF file path"),
      blackAndWhite: z.boolean().optional().describe("Export in black and white"),
    },
    async (args: { schematicPath: string; outputPath: string; blackAndWhite?: boolean }) => {
      const result = await callKicadScript("export_schematic_pdf", args);
      if (result.success) {
        return {
          content: [
            {
              type: "text",
              text: `Exported schematic PDF to ${result.file?.path || args.outputPath}`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text",
            text: `Failed to export PDF: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // Get schematic view (rasterized image)
  server.tool(
    "get_schematic_view",
    "A picture of the whole sheet (PNG, or SVG). Use it to judge the layout: overlaps, spacing, text. " +
      "To check connections use run_erc, list_schematic_nets or get_schematic_pin_locations instead: a " +
      "picture does not show whether a wire really joins a pin.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      format: z.enum(["png", "svg"]).optional().describe("Output format (default: png)"),
      width: z.number().optional().describe("Image width in pixels (default: 1200)"),
      height: z.number().optional().describe("Image height in pixels (default: 900)"),
    },
    async (args: {
      schematicPath: string;
      format?: "png" | "svg";
      width?: number;
      height?: number;
    }) => {
      const result = await callKicadScript("get_schematic_view", args);
      if (result.success) {
        if (result.format === "svg") {
          const parts: { type: "text"; text: string }[] = [];
          if (result.message) {
            parts.push({ type: "text", text: result.message });
          }
          parts.push({
            type: "text",
            text: result.imageData || "",
          });
          return { content: parts };
        }
        // PNG — return as base64 image
        return {
          content: [
            {
              type: "image" as const,
              data: result.imageData,
              mimeType: "image/png",
            },
            {
              type: "text" as const,
              text:
                `Whole sheet ${args.schematicPath.split(/[\\/]/).pop()}, ` +
                `${result.width ?? args.width ?? 1200} x ${result.height ?? args.height ?? 900} pixels`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text",
            text: `Failed to get schematic view: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // Run Electrical Rules Check (ERC)
  server.tool(
    "run_erc",
    "KiCad's Electrical Rules Check of the whole project. The reply counts errors and warnings, then lists every one, " +
      "grouped by type and sheet with parts and pins named (U1.4 IO4). A sub-sheet is checked from its project's " +
      "root, because alone it gives wrong results.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file, root or sub-sheet"),
      sheetOnly: z
        .boolean()
        .optional()
        .describe("Check only the given file, without the rest of the project (default false)"),
    },
    async (args: { schematicPath: string; sheetOnly?: boolean }) => {
      const result = await callKicadScript("run_erc", args);
      if (!result.success) {
        const details = result.errorDetails ? "\n" + result.errorDetails : "";
        return textReply(`ERC failed: ${result.message || "Unknown error"}${details}`, true);
      }
      return textReply(ercLines(result, args.schematicPath).join("\n"));
    },
  );

  // Generate netlist
  server.tool(
    "generate_netlist",
    "The parts of the project (value, footprint) and its nets with all their pins, as text. Writes no file; " +
      "for a Spice, KiCad XML, Cadstar or OrcadPCB2 file use export_netlist. For the nets alone " +
      "list_schematic_nets is shorter.",
    {
      schematicPath: z.string().describe("Absolute path to the .kicad_sch schematic file"),
    },
    async (args: { schematicPath: string }) => {
      const result = await callKicadScript("generate_netlist", args);
      if (!result.success || !result.netlist)
        return textReply(`Failed to generate netlist: ${result.message || "Unknown error"}`, true);
      return textReply(netlistLines(result, args.schematicPath).join("\n"));
    },
  );

  // Sync schematic to PCB board (equivalent to KiCAD F8 / "Update PCB from Schematic")
  server.tool(
    "sync_schematic_to_board",
    "Update the board from the schematic (KiCad's F8): adds missing parts, sets pad nets, values and fields, saves. Run it after the schematic is done and after every change to it. New parts are laid out in rows beside the outline, one block per sheet, never on top of others; then place them with suggest_placement or place_parts. Reply: counts, new parts per sheet, one line per change to a part already on the board, pads without a net only counted.",
    {
      schematicPath: z.string().describe("Absolute path to the .kicad_sch schematic file"),
      boardPath: z.string().describe("Absolute path to the .kicad_pcb board file"),
      dryRun: z
        .boolean()
        .optional()
        .describe(
          "Report every change (pad nets, values, fields, footprints added) without saving. " +
            "The sync overwrites board values and fields with the schematic's, so preview first " +
            "on a board that was edited after its last sync.",
        ),
      replaceFootprints: z
        .boolean()
        .optional()
        .describe(
          "Swap footprints whose library ID differs from the symbol's footprint, keeping position, " +
            "rotation, side and symbol link (KiCad F8: 'Replace footprints with those specified by symbols').",
        ),
      deleteUnusedFootprints: z
        .boolean()
        .optional()
        .describe(
          "Delete footprints with no symbol in the schematic; board-only and locked footprints are kept, " +
            "and a footprint whose symbol UUID matches a schematic symbol is renamed to it (re-annotation), " +
            "never deleted (KiCad F8: 'Delete footprints with no symbols'). Refused, like replaceFootprints, " +
            "while the board is open in KiCad (session pinned to IPC) unless dryRun.",
        ),
    },
    async (args: {
      schematicPath: string;
      boardPath: string;
      dryRun?: boolean;
      replaceFootprints?: boolean;
      deleteUnusedFootprints?: boolean;
    }) => {
      const result = await callKicadScript("sync_schematic_to_board", args);
      return syncReply(result);
    },
  );

  server.tool(
    "backannotate_footprints",
    "Copy footprint assignments from a .kicad_pcb back into the schematic's Footprint " +
      "fields — the reverse of sync_schematic_to_board. After a layout pass the board is " +
      "the side that is right: footprints get swapped in pcbnew, and imported projects land " +
      "with schematic-side fields that never matched the placed parts. Matching is by " +
      "reference designator, taken from each symbol's (instances ...) block so a sheet " +
      "placed more than once contributes all of its designators; virtual references " +
      "starting with '#' (power, ground) are skipped, and every unit of a multi-unit " +
      "symbol is updated. Only the quoted value is rewritten, so field visibility, font " +
      "and position survive. Ambiguous cases are reported under 'conflicts' and left " +
      "unwritten; footprints with no matching symbol under 'notInSchematic'.",
    {
      boardPath: z.string().describe("Absolute path to the .kicad_pcb board file"),
      schematicPath: z
        .string()
        .optional()
        .describe(
          "Single sheet to update. Omit to walk the sheet tree from the root schematic " +
            "named after the board, which is what a hierarchical design needs; local " +
            "history, backup copies and other projects under the same directory are left alone.",
        ),
      references: z
        .array(z.string())
        .optional()
        .describe("Limit the update to these reference designators"),
      addMissing: z
        .boolean()
        .optional()
        .describe("Add a Footprint field to instances that have none (default true)"),
      dryRun: z.boolean().optional().describe("Report the changes without writing them"),
    },
    async (args: {
      boardPath: string;
      schematicPath?: string;
      references?: string[];
      addMissing?: boolean;
      dryRun?: boolean;
    }) => {
      const result = await callKicadScript("backannotate_footprints", args);
      return {
        content: [{ type: "text", text: JSON.stringify(result, null, 2) }],
      };
    },
  );

  server.tool(
    "create_board_from_schematic",
    "Create a new .kicad_pcb file from a schematic, then update the PCB from that schematic so footprints and nets are present.",
    {
      schematicPath: z.string().describe("Absolute path to the .kicad_sch schematic file"),
      boardPath: z
        .string()
        .optional()
        .describe("Destination .kicad_pcb path; defaults next to schematic"),
      overwrite: z.boolean().optional().describe("Replace boardPath if it already exists"),
    },
    async (args: { schematicPath: string; boardPath?: string; overwrite?: boolean }) => {
      const result = await callKicadScript("create_board_from_schematic", args);
      return {
        content: [{ type: "text", text: JSON.stringify(result, null, 2) }],
      };
    },
  );

  // ============================================================
  // Schematic Analysis Tools (read-only)
  // ============================================================

  // Get a zoomed view of a schematic region
  server.tool(
    "get_schematic_view_region",
    "A picture of one part of the sheet, given by two corners in mm; raise width and height for more detail " +
      "(e.g. 1600 x 1200). For the layout only: to check connections use run_erc, list_schematic_nets or " +
      "get_schematic_pin_locations instead.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch schematic file"),
      x1: z.number().describe("Left X coordinate of the region in mm"),
      y1: z.number().describe("Top Y coordinate of the region in mm"),
      x2: z.number().describe("Right X coordinate of the region in mm"),
      y2: z.number().describe("Bottom Y coordinate of the region in mm"),
      format: z.enum(["png", "svg"]).optional().describe("Output image format (default: png)"),
      width: z.number().optional().describe("Output image width in pixels (default: 800)"),
      height: z.number().optional().describe("Output image height in pixels (default: 600)"),
    },
    async (args: {
      schematicPath: string;
      x1: number;
      y1: number;
      x2: number;
      y2: number;
      format?: string;
      width?: number;
      height?: number;
    }) => {
      const result = await callKicadScript("get_schematic_view_region", args);
      if (result.success && result.imageData) {
        if (result.format === "svg") {
          return { content: [{ type: "text", text: result.imageData }] };
        }
        return {
          content: [
            {
              type: "image" as const,
              data: result.imageData,
              mimeType: "image/png",
            },
            {
              type: "text" as const,
              text:
                `${args.schematicPath.split(/[\\/]/).pop()}, region ${at([args.x1, args.y1])} to ` +
                `${at([args.x2, args.y2])} mm, ${args.width ?? 800} x ${args.height ?? 600} pixels`,
            },
          ],
        };
      }
      return textReply(`Failed: ${result.message || "Unknown error"}`, true);
    },
  );

  // Legibility: what a reader trips over
  server.tool(
    "check_schematic_legibility",
    "Checks whether a person can read a schematic sheet: what ERC and a netlist cannot see. " +
      "Texts are measured on KiCad's own drawing of the sheet, so any default font is right; without " +
      "kicad-cli they are estimated, and the answer says so. Reports text over text (a symbol's own " +
      "fields and pin texts included), texts too close to tell apart (in one line they read as one " +
      "word), text over another symbol's body, a symbol's own field across a drawn line of its body " +
      "(inside an IC's rectangle or beside a capacitor's plates is fine), body over body, a wire " +
      "through a text (a label's own wire only touches its edge), pin texts that collide inside a " +
      "library symbol (repair the symbol), items on the title block or outside the frame, and a " +
      "field stored upside down. Each problem comes with its box in sheet mm; look at it with " +
      "get_schematic_view_region.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch sheet to check (one sheet)"),
      maxProblems: z
        .number()
        .optional()
        .describe("Most problems to list (default 200); counts always cover all"),
    },
    async (args: { schematicPath: string; maxProblems?: number }) => {
      const result = await callKicadScript("check_schematic_legibility", args);
      if (result.success) {
        const counts = Object.entries(result.counts || {})
          .map(([k, v]) => `${k}: ${v}`)
          .join(", ");
        const lines = [
          `${result.total} legibility problem(s)${counts ? ` (${counts})` : ""}, ` +
            `texts ${result.textMeasured || "estimated"}`,
        ];
        (result.problems || []).forEach((p: any) => {
          const b = p.box;
          lines.push(`  ${p.kind.padEnd(19)} ${p.items}  @(${b.x0},${b.y0})-(${b.x1},${b.y1})`);
        });
        return { content: [{ type: "text", text: lines.join("\n") }] };
      }
      return {
        content: [{ type: "text", text: `Failed: ${result.message || "Unknown error"}` }],
        isError: true,
      };
    },
  );

  // Find overlapping elements
  server.tool(
    "find_overlapping_elements",
    "Detect spatially overlapping symbols, wires, and labels in the schematic. Finds duplicate power symbols at the same position, collinear overlapping wires, and labels stacked on top of each other.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch schematic file"),
      tolerance: z
        .number()
        .optional()
        .describe(
          "Distance threshold in mm for label proximity and wire collinearity checks. Symbol overlap uses bounding-box intersection. (default: 0.5)",
        ),
    },
    async (args: { schematicPath: string; tolerance?: number }) => {
      const result = await callKicadScript("find_overlapping_elements", args);
      if (result.success) {
        const lines = [`Found ${result.totalOverlaps} overlap(s):`];
        const syms: any[] = result.overlappingSymbols || [];
        const lbls: any[] = result.overlappingLabels || [];
        const wires: any[] = result.overlappingWires || [];
        if (syms.length) {
          lines.push(`\nOverlapping symbols (${syms.length}):`);
          syms.slice(0, 20).forEach((o: any) => {
            lines.push(
              `  ${o.element1.reference} ↔ ${o.element2.reference} (${o.distance}mm) [${o.type}]`,
            );
          });
        }
        if (lbls.length) {
          lines.push(`\nOverlapping labels (${lbls.length}):`);
          lbls.slice(0, 20).forEach((o: any) => {
            lines.push(`  "${o.element1.name}" ↔ "${o.element2.name}" (${o.distance}mm)`);
          });
        }
        if (wires.length) {
          lines.push(`\nOverlapping wires (${wires.length}):`);
          wires.slice(0, 20).forEach((o: any) => {
            lines.push(
              `  wire @ (${o.wire1.start.x},${o.wire1.start.y})→(${o.wire1.end.x},${o.wire1.end.y}) overlaps with another`,
            );
          });
        }
        return { content: [{ type: "text", text: lines.join("\n") }] };
      }
      return {
        content: [{ type: "text", text: `Failed: ${result.message || "Unknown error"}` }],
      };
    },
  );

  // Get elements in a region
  server.tool(
    "get_elements_in_region",
    "List all symbols, wires, and labels within a rectangular region of the schematic. Useful for understanding what is in a specific area before modifying it.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch schematic file"),
      x1: z.number().describe("Left X coordinate of the region in mm"),
      y1: z.number().describe("Top Y coordinate of the region in mm"),
      x2: z.number().describe("Right X coordinate of the region in mm"),
      y2: z.number().describe("Bottom Y coordinate of the region in mm"),
    },
    async (args: { schematicPath: string; x1: number; y1: number; x2: number; y2: number }) => {
      const result = await callKicadScript("get_elements_in_region", args);
      if (result.success) {
        const c = result.counts;
        const lines = [
          `Region (${args.x1},${args.y1})→(${args.x2},${args.y2}): ${c.symbols} symbols, ${c.wires} wires, ${c.labels} labels`,
        ];
        const syms: any[] = result.symbols || [];
        if (syms.length) {
          lines.push("\nSymbols:");
          syms.forEach((s: any) => {
            const pinCount = s.pins ? Object.keys(s.pins).length : 0;
            lines.push(
              `  ${s.reference} (${s.libId}) @ (${s.position.x}, ${s.position.y}) [${pinCount} pins]`,
            );
          });
        }
        const wires: any[] = result.wires || [];
        if (wires.length) {
          lines.push(`\nWires (${wires.length}):`);
          wires.slice(0, 30).forEach((w: any) => {
            lines.push(`  (${w.start.x},${w.start.y}) → (${w.end.x},${w.end.y})`);
          });
          if (wires.length > 30) lines.push(`  ... and ${wires.length - 30} more`);
        }
        const labels: any[] = result.labels || [];
        if (labels.length) {
          lines.push(`\nLabels (${labels.length}):`);
          labels.forEach((l: any) => {
            lines.push(`  "${l.name}" [${l.type}] @ (${l.position.x}, ${l.position.y})`);
          });
        }
        return { content: [{ type: "text", text: lines.join("\n") }] };
      }
      return {
        content: [{ type: "text", text: `Failed: ${result.message || "Unknown error"}` }],
      };
    },
  );

  // Find wires crossing symbols
  server.tool(
    "find_wires_crossing_symbols",
    "Find all wires that cross over component symbol bodies. Wires passing over symbols are unacceptable in schematics — they indicate routing mistakes where a wire was drawn across a component instead of around it. " +
      "Also lists, under pinsOnWireInterior (with pinsOnWireInteriorCount), every symbol pin, power pins included, that lies on the middle of a wire without being connected to it: " +
      "KiCad joins a pin to a wire only where the wire ends or where a junction sits on the pin, so a label there does not connect it to the wire. " +
      "collisions and count are unchanged.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch schematic file"),
    },
    async (args: { schematicPath: string }) => {
      const result = await callKicadScript("find_wires_crossing_symbols", args);
      if (result.success) {
        const collisions: any[] = result.collisions || [];
        const lines = [`Found ${collisions.length} wire(s) crossing symbols:`];
        collisions.slice(0, 30).forEach((c: any, i: number) => {
          lines.push(
            `  ${i + 1}. Wire (${c.wire.start.x},${c.wire.start.y})→(${c.wire.end.x},${c.wire.end.y}) crosses ${c.component.reference} (${c.component.libId})`,
          );
        });
        if (collisions.length > 30) lines.push(`  ... and ${collisions.length - 30} more`);
        const pinsOnWire: any[] = result.pinsOnWireInterior || [];
        lines.push(`Found ${pinsOnWire.length} pin(s) on a wire's interior, not connected to it:`);
        pinsOnWire.slice(0, 30).forEach((p: any, i: number) => {
          lines.push(
            `  ${i + 1}. ${p.component.reference} pin ${p.pin} at (${p.pinPosition.x},${p.pinPosition.y}) lies on wire (${p.wire.start.x},${p.wire.start.y})→(${p.wire.end.x},${p.wire.end.y})`,
          );
        });
        if (pinsOnWire.length > 30) lines.push(`  ... and ${pinsOnWire.length - 30} more`);
        return { content: [{ type: "text", text: lines.join("\n") }] };
      }
      return {
        content: [{ type: "text", text: `Failed: ${result.message || "Unknown error"}` }],
      };
    },
  );

  // List floating net labels
  server.tool(
    "list_floating_labels",
    "Returns all net labels in the schematic that are not connected to any component pin. " +
      "A label is 'floating' when no component pin falls on the wire-network reachable from the " +
      "label's position. Floating labels indicate misplaced or off-grid labels that cause ERC errors. " +
      "Does not require the KiCAD UI to be running.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch schematic file"),
    },
    async (args: { schematicPath: string }) => {
      const result = await callKicadScript("list_floating_labels", args);
      if (result.success) {
        const labels: any[] = result.floating_labels || [];
        if (labels.length === 0) {
          return { content: [{ type: "text", text: "No floating labels found." }] };
        }
        const lines: string[] = [`Found ${labels.length} floating label(s):\n`];
        labels.slice(0, 50).forEach((lbl: any) => {
          lines.push(`  "${lbl.name}" (${lbl.type}) at (${lbl.x}, ${lbl.y})`);
        });
        if (labels.length > 50) {
          lines.push(`  ... and ${labels.length - 50} more`);
        }
        return { content: [{ type: "text", text: lines.join("\n") }] };
      }
      return {
        content: [{ type: "text", text: `Failed: ${result.message || "Unknown error"}` }],
      };
    },
  );

  // Find orphaned wires
  server.tool(
    "find_orphaned_wires",
    "Find wire segments with at least one dangling endpoint — not connected to a component pin, " +
      "net label, or another wire. Orphaned wires cause ERC 'wire end unconnected' errors. " +
      "Does not require the KiCad UI to be running.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch schematic file"),
    },
    async (args: { schematicPath: string }) => {
      const result = await callKicadScript("find_orphaned_wires", args);
      if (result.success) {
        const wires: any[] = result.orphaned_wires || [];
        if (wires.length === 0) {
          return { content: [{ type: "text", text: "No orphaned wires found." }] };
        }
        const lines: string[] = [`Found ${wires.length} orphaned wire(s):\n`];
        wires.slice(0, 50).forEach((w: any) => {
          const dangling = w.dangling_ends.map((e: any) => `(${e.x}, ${e.y})`).join(", ");
          lines.push(
            `  wire (${w.start.x}, ${w.start.y})→(${w.end.x}, ${w.end.y})  dangling end(s): ${dangling}`,
          );
        });
        if (wires.length > 50) lines.push(`  ... and ${wires.length - 50} more`);
        return { content: [{ type: "text", text: lines.join("\n") }] };
      }
      return {
        content: [{ type: "text", text: `Failed: ${result.message || "Unknown error"}` }],
      };
    },
  );

  // Snap schematic elements to grid
  server.tool(
    "snap_to_grid",
    "Snap schematic element coordinates to the nearest grid point. " +
      "KiCAD uses exact integer matching for connectivity, so off-grid coordinates cause wires " +
      "that look connected to fail ERC checks. " +
      "Modifies the .kicad_sch file in place. Does not require the KiCAD UI to be running.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch schematic file"),
      gridSize: z
        .number()
        .optional()
        .describe(
          "Grid spacing in mm (default: 1.27 mm = 50 mil, the KiCad connection grid; " +
            "do NOT use 2.54 — snapping to a 100 mil grid moves pins off their 50 mil " +
            "positions and breaks connectivity)",
        ),
      elements: z
        .array(z.enum(["wires", "junctions", "labels", "components"]))
        .optional()
        .describe(
          'Element types to snap (default: ["wires", "junctions", "labels"]). ' +
            '"components" is opt-in — moving a component without re-routing wires creates new mismatches.',
        ),
    },
    async (args: { schematicPath: string; gridSize?: number; elements?: string[] }) => {
      const result = await callKicadScript("snap_to_grid", args);
      if (result.success) {
        return { content: [{ type: "text", text: result.message }] };
      }
      return {
        content: [{ type: "text", text: `Failed: ${result.message || "Unknown error"}` }],
      };
    },
  );

  // Off-grid geometry lint (report + safe surgical snap)
  server.tool(
    "lint_offgrid",
    "Report every off-grid connection-relevant coordinate in a schematic — wire/bus " +
      "endpoints, symbol origins, label/junction/no_connect anchors — and optionally snap " +
      "them to the nearest grid point (fix: true). KiCad's connection grid is fixed at " +
      "50 mil (1.27 mm) and junction placement uses exact matching, so a single off-grid " +
      "endpoint can poison junction placement for a whole sheet. Unlike snap_to_grid " +
      "(whole-file rewrite), fixes here are byte-exact text splices that preserve file " +
      "formatting; (lib_symbols) content and property field positions are never touched. " +
      "Offenders more than 0.5 mm off-grid are reported as NEEDS HUMAN and never auto-snapped.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch schematic file"),
      fix: z.boolean().optional().describe("Snap offenders in place (default false: report only)"),
      gridSize: z
        .number()
        .optional()
        .describe("Grid spacing in mm (default: 1.27 mm = 50 mil, the KiCad connection grid)"),
    },
    async (args: { schematicPath: string; fix?: boolean; gridSize?: number }) => {
      const result = await callKicadScript("lint_offgrid", args);
      if (result.success) {
        const lines: string[] = [result.message];
        const offenders = result.offenders ?? [];
        const auto = offenders.filter((o: any) => !o.needsHuman);
        const human = offenders.filter((o: any) => o.needsHuman);
        auto.slice(0, 50).forEach((o: any) => {
          lines.push(
            `  (${o.x}, ${o.y}) -> (${o.snappedX}, ${o.snappedY}) offset ${o.offsetMm}mm [${o.type}] line ${o.line}`,
          );
        });
        if (auto.length > 50) lines.push(`  ... and ${auto.length - 50} more`);
        if (human.length > 0) {
          lines.push("NEEDS HUMAN (>0.5mm off-grid, never auto-snapped):");
          human.forEach((o: any) => {
            lines.push(`  (${o.x}, ${o.y}) offset ${o.offsetMm}mm [${o.type}] line ${o.line}`);
          });
        }
        return { content: [{ type: "text", text: lines.join("\n") }] };
      }
      return {
        content: [{ type: "text", text: `Failed: ${result.message || "Unknown error"}` }],
      };
    },
  );

  server.tool(
    "get_net_at_point",
    "Returns the net name at a given (x, y) coordinate in a schematic, or null if no net label " +
      "or wire endpoint is present at that position. Faster than get_pin_net when you only need " +
      "the net name at a known coordinate and don't need pin traversal.",
    {
      schematicPath: z.string().describe("Path to the schematic file (.kicad_sch)"),
      x: z.number().describe("X coordinate in mm"),
      y: z.number().describe("Y coordinate in mm"),
    },
    async (args: { schematicPath: string; x: number; y: number }) => {
      const result = await callKicadScript("get_net_at_point", args);
      if (result.success) {
        const netName = result.net_name ?? null;
        const source = result.source ?? null;
        const pos = result.position;
        return {
          content: [
            {
              type: "text",
              text:
                `Net at (${pos?.x ?? args.x}, ${pos?.y ?? args.y}): ` +
                (netName !== null ? netName : "(none)") +
                (source ? ` [source: ${source}]` : ""),
            },
          ],
        };
      } else {
        return {
          content: [
            {
              type: "text",
              text: `Failed to get net at point: ${result.message || "Unknown error"}`,
            },
          ],
          isError: true,
        };
      }
    },
  );

  // Add hierarchical label to a sub-sheet
  server.tool(
    "add_schematic_hierarchical_label",
    "Add a hierarchical label (sheet interface port) to a sub-sheet schematic. " +
      "Hierarchical labels are the connection points that link a sub-sheet to its " +
      "parent via sheet pins. The label text must exactly match the corresponding " +
      "sheet pin name.",
    {
      schematicPath: z.string().describe("Path to the sub-sheet .kicad_sch file"),
      text: z.string().describe("Label text (e.g. 'SD_CLK') — must match the sheet pin name"),
      position: pointSchema.describe("Position in mm, as [x, y] or {x, y}"),
      shape: z
        .enum(["input", "output", "bidirectional"])
        .describe("Signal direction from the sub-sheet's perspective"),
      orientation: z
        .number()
        .optional()
        .describe("Rotation in degrees: 0=label points right, 180=label points left (default: 0)"),
    },
    async (args: {
      schematicPath: string;
      text: string;
      position: number[] | { x: number; y: number };
      shape: "input" | "output" | "bidirectional";
      orientation?: number;
    }) => {
      const result = await callKicadScript("add_schematic_hierarchical_label", args);
      if (result.success) {
        return {
          content: [
            {
              type: "text" as const,
              text: result.message || `Added hierarchical label '${args.text}'`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text" as const,
            text: `Failed to add hierarchical label: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // List free-form text annotations in schematic
  server.tool(
    "list_schematic_texts",
    "List all free-form text annotations (notes, headings, documentation strings) in the schematic. " +
      "Returns the uuid (for edit_schematic_text and delete_schematic_text), position, angle, font " +
      "size, bold/italic flags, and justification for each text element. " +
      "Optionally filter by a substring match on the text content.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      text: z
        .string()
        .optional()
        .describe("Case-insensitive substring filter — only return texts containing this string"),
    },
    async (args: { schematicPath: string; text?: string }) => {
      const result = await callKicadScript("list_schematic_texts", args);
      if (result.success) {
        const texts = result.texts || [];
        if (texts.length === 0) {
          return {
            content: [{ type: "text" as const, text: "No text annotations found in schematic." }],
          };
        }
        const lines = texts.map(
          (t: any) =>
            `  ${t.uuid || "(no uuid)"} "${t.text}" at (${t.position.x}, ${t.position.y})` +
            (t.angle ? ` angle=${t.angle}` : "") +
            ` size=${t.font_size}` +
            (t.bold ? " bold" : "") +
            (t.italic ? " italic" : "") +
            ` justify=${t.justify}`,
        );
        return {
          content: [
            {
              type: "text" as const,
              text: `Text annotations (${texts.length}):\n${lines.join("\n")}`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text" as const,
            text: `Failed to list text annotations: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // Set the sheet's paper size
  server.tool(
    "set_schematic_paper",
    "Set a schematic sheet's paper size and orientation (Page Settings in KiCad). " +
      "New schematics start on A4; use A3 or larger when the parts do not fit. " +
      "Changes no connectivity.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      paper: z
        .string()
        .describe(
          "Paper size, any case: A5, A4, A3, A2, A1, A0, A, B, C, D, E, USLetter, USLegal, USLedger",
        ),
      portrait: z.boolean().optional().describe("Portrait orientation (default: landscape)"),
    },
    async (args: { schematicPath: string; paper: string; portrait?: boolean }) => {
      const result = await callKicadScript("set_schematic_paper", args);
      return {
        content: [
          {
            type: "text" as const,
            text: result.success
              ? result.message
              : `Failed to set paper size: ${result.message || "Unknown error"}`,
          },
        ],
        ...(result.success ? {} : { isError: true }),
      };
    },
  );

  // Add free-form text annotation to schematic
  server.tool(
    "add_schematic_text",
    "Add a free-form text annotation to the schematic. " +
      "Use this to add notes, labels, section headings, or documentation strings " +
      "directly on the schematic canvas. Unlike net labels, text annotations have " +
      "no electrical significance.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      text: z.string().describe("Text content to display"),
      position: pointSchema.describe("Position in schematic mm coordinates, as [x, y] or {x, y}"),
      angle: z.number().optional().describe("Rotation angle in degrees (default: 0)"),
      fontSize: z.number().optional().describe("Font size in mm (default: 1.27)"),
      bold: z.boolean().optional().describe("Bold text (default: false)"),
      italic: z.boolean().optional().describe("Italic text (default: false)"),
      justify: z
        .enum(["left", "center", "right"])
        .optional()
        .describe("Horizontal text justification (default: left)"),
    },
    async (args: {
      schematicPath: string;
      text: string;
      position: number[] | { x: number; y: number };
      angle?: number;
      fontSize?: number;
      bold?: boolean;
      italic?: boolean;
      justify?: "left" | "center" | "right";
    }) => {
      const result = await callKicadScript("add_schematic_text", args);
      if (result.success) {
        return {
          content: [
            {
              type: "text" as const,
              text: result.message || "Text annotation added successfully",
            },
          ],
        };
      } else {
        return {
          content: [
            {
              type: "text" as const,
              text: `Failed to add text annotation: ${result.message || "Unknown error"}`,
            },
          ],
          isError: true,
        };
      }
    },
  );

  // Schematic rectangles (graphic boxes drawn on the sheet, #525)
  const point = pointSchema;
  const rgba = z
    .array(z.number())
    .length(4)
    .describe("[r, g, b, a]: r, g, b from 0 to 255 and a (opacity) from 0 to 1");

  server.tool(
    "list_schematic_rectangles",
    "List the rectangles drawn on a schematic sheet (graphic boxes, such as a titled box " +
      "around a group of parts). Returns each one's uuid, start and end corners in mm, " +
      "stroke and fill, plus the corner radius and locked flag when KiCad wrote them. " +
      "Rectangles inside symbol bodies are not included. Use the uuid with " +
      "set_schematic_rectangle to move, resize, restyle or delete one.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
    },
    async (args: { schematicPath: string }) => {
      const result = await callKicadScript("list_schematic_rectangles", args);
      if (result.success) {
        const rects = result.rectangles || [];
        if (rects.length === 0) {
          return {
            content: [{ type: "text" as const, text: "No rectangles found on this sheet." }],
          };
        }
        const lines = rects.map(
          (r: any) =>
            `  ${r.uuid}: (${r.start.x}, ${r.start.y}) to (${r.end.x}, ${r.end.y})` +
            ` stroke=${r.stroke.type}/${r.stroke.width}mm fill=${r.fill.type}` +
            (r.radius ? ` radius=${r.radius}` : "") +
            (r.locked ? " locked" : ""),
        );
        return {
          content: [
            {
              type: "text" as const,
              text: `Rectangles (${rects.length}):\n${lines.join("\n")}\n\n${JSON.stringify(rects, null, 2)}`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text" as const,
            text: `Failed to list rectangles: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  server.tool(
    "set_schematic_rectangle",
    "Create, change or delete a rectangle drawn on a schematic sheet. " +
      "Without uuid it creates one from start and end (corners in mm) and returns its uuid. " +
      "With uuid it changes only the fields given (start, end, stroke, fill); a stroke or fill " +
      "given in part keeps the rest. With uuid and delete: true it removes the rectangle. " +
      "An unknown uuid is an error that lists the rectangles on the sheet " +
      "(see list_schematic_rectangles). A corner radius is not written, because KiCad 9 " +
      "cannot load one; an existing radius is kept when a rectangle is edited.",
    {
      schematicPath: z.string().describe("Path to the .kicad_sch file"),
      uuid: z
        .string()
        .optional()
        .describe("Rectangle to change or delete; leave out to create a new one"),
      start: point.optional().describe("First corner in mm, as [x, y] or {x, y}"),
      end: point.optional().describe("Opposite corner in mm, as [x, y] or {x, y}"),
      stroke: z
        .object({
          width: z
            .number()
            .min(0)
            .optional()
            .describe("Line width in mm; 0 (default) is KiCad's default width"),
          type: z
            .enum(["default", "solid", "dash", "dot", "dash_dot", "dash_dot_dot"])
            .optional()
            .describe("Line style (default: default)"),
          color: rgba.optional(),
        })
        .optional()
        .describe("Outline style"),
      fill: z
        .object({
          type: z
            .enum(["none", "outline", "background", "color"])
            .optional()
            .describe("none (default), outline, background, or color (needs fill.color)"),
          color: rgba.optional(),
        })
        .optional()
        .describe("Fill style"),
      delete: z
        .boolean()
        .optional()
        .describe("With uuid: remove the rectangle (no other fields allowed)"),
    },
    async (args: {
      schematicPath: string;
      uuid?: string;
      start?: number[] | { x: number; y: number };
      end?: number[] | { x: number; y: number };
      stroke?: { width?: number; type?: string; color?: number[] };
      fill?: { type?: string; color?: number[] };
      delete?: boolean;
    }) => {
      const result = await callKicadScript("set_schematic_rectangle", args);
      if (result.success) {
        const detail = result.rectangle ? `\n${JSON.stringify(result.rectangle, null, 2)}` : "";
        return {
          content: [
            {
              type: "text" as const,
              text: `${result.message || "Rectangle updated"} (uuid ${result.uuid})${detail}`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text" as const,
            text: `Failed to set rectangle: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // Add sheet pin to a sheet block on the parent schematic
  server.tool(
    "add_sheet_pin",
    "Add a pin to a sheet symbol block on the parent schematic. Sheet pins are the " +
      "parent-side connection points that correspond to hierarchical labels in the " +
      "sub-sheet. The pinName must exactly match a hierarchical_label in the sub-sheet.",
    {
      schematicPath: z.string().describe("Path to the PARENT .kicad_sch file"),
      sheetName: z
        .string()
        .describe("Sheet name as it appears in the Sheetname property (e.g. 'Storage')"),
      pinName: z.string().describe("Pin name — must match a hierarchical_label in the sub-sheet"),
      pinType: z
        .enum(["input", "output", "bidirectional"])
        .describe("Signal direction (should match the sub-sheet hierarchical label shape)"),
      position: z
        .union([z.array(z.number()).length(2), z.object({ x: z.number(), y: z.number() })])
        .optional()
        .describe(
          "Position in mm, [x, y] or {x, y}; snapped to the block's edge and the grid. Default: next free place",
        ),
      orientation: z
        .number()
        .optional()
        .describe(
          "Edge: 0=right, 90=top, 180=left, 270=bottom. Default: the edge nearest to position",
        ),
    },
    async (args: any) => reply(await callKicadScript("add_sheet_pin", args)),
  );
}
