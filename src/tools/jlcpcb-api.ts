/**
 * JLCPCB API tools for KiCAD MCP server
 * Provides access to JLCPCB's complete parts catalog via their API
 */

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { reply } from "./sourcing.js";

export function registerJLCPCBApiTools(server: McpServer, callKicadScript: Function) {
  // Download JLCPCB parts database
  server.tool(
    "download_jlcpcb_database",
    `Download the JLCPCB parts catalog to a local SQLite database for fast offline search.

Sources (no API credentials required by default):
  - cdfer (default): in-stock subset (~480k parts, ~400 MB download). Single file,
    no extra tools — the most reliable path, especially on Windows.
  - yaqwsx: the FULL catalog (all parts incl. out-of-stock, ~2.9M parts, ~230 MB download).
    Use source="yaqwsx" if you specifically want everything. Requires a 7z CLI.
  - official: official JLCPCB API, used only if JLCPCB_APP_ID/JLCPCB_API_KEY/
    JLCPCB_API_SECRET are set.

One-time setup; downloads resume automatically if interrupted. Re-run with
force=true to refresh.`,
    {
      force: z
        .boolean()
        .optional()
        .default(false)
        .describe("Force re-download even if database exists"),
      source: z
        .enum(["cdfer", "yaqwsx", "official"])
        .optional()
        .describe(
          'Force one source. "cdfer" (default) = in-stock subset, no 7z needed. ' +
            '"yaqwsx" = FULL catalog, ~2.9M parts (needs a 7z CLI). "official" = JLCPCB API (needs creds).',
        ),
    },
    async (args: { force?: boolean; source?: "cdfer" | "yaqwsx" | "official" }) => {
      const result = await callKicadScript("download_jlcpcb_database", args);
      if (result.success) {
        return {
          content: [
            {
              type: "text",
              text:
                `✓ Successfully downloaded JLCPCB parts database\n\n` +
                `Source: ${result.source}\n` +
                (result.catalog_last_modified
                  ? `Catalog dated: ${result.catalog_last_modified}` +
                    (typeof result.catalog_age_days === "number"
                      ? ` (~${result.catalog_age_days} days old)`
                      : "") +
                    `\n`
                  : "") +
                `Total parts: ${result.total_parts}\n` +
                `Basic parts: ${result.basic_parts}\n` +
                `Extended parts: ${result.extended_parts}\n` +
                `Database size: ${result.db_size_mb} MB\n` +
                `Database path: ${result.db_path}` +
                (result.warning ? `\n\n⚠ ${result.warning}` : ""),
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text",
            text: `✗ Failed to download JLCPCB database: ${result.message || "Unknown error"}`,
          },
        ],
        isError: true,
      };
    },
  );

  // Search JLCPCB parts
  server.tool(
    "search_jlcpcb_parts",
    `Find parts in the local JLCPCB catalogue. Values are read, not matched as text: 10uF = 10µF = 10u, 4k7 = 4.7k, NP0 = C0G. A voltage, current or power is a minimum, a tolerance a maximum. Best first: exact value and package, then Basic, Preferred, Extended, stock, price.
Example: {"query": "10uF 0402 X5R 6.3V"} or {"query": "TPS54202DDC"}.
Reply: a count, then one line per part: number, Basic/Preferred/Extended, data, package | MPN maker | stock | price. If nothing matches, the first line says which requirement was dropped and "!" marks what a part lacks. For all parts of a schematic use source_schematic_parts (one call).`,
    {
      query: z
        .string()
        .optional()
        .describe(
          "Value, package, ratings, words or part number, e.g. '100nF 0402 16V X7R', '10k 0603 1%', 'AMS1117-3.3'",
        ),
      category: z.string().optional().describe("Only this category, e.g. 'Schottky'"),
      package: z.string().optional().describe("Package, e.g. '0603', 'SOT-23-6'"),
      library_type: z
        .enum(["Basic", "Extended", "Preferred", "All"])
        .optional()
        .default("All")
        .describe("Extended parts cost a loading fee of 3 USD per number and order"),
      manufacturer: z.string().optional().describe("Only this manufacturer"),
      in_stock: z.boolean().optional().default(true).describe("Only parts in stock"),
      limit: z.number().optional().default(8).describe("Number of parts listed"),
      quantity: z
        .number()
        .optional()
        .describe("Pieces to buy: also shows the price at this quantity"),
    },
    async (args: any) => reply(await callKicadScript("search_jlcpcb_parts", args)),
  );

  // Get JLCPCB part details
  server.tool(
    "get_jlcpcb_part",
    `Data of one or several parts by LCSC number, e.g. {"lcsc_number": ["C25744", "C1525"]}.
Reply: two lines per part: data, stock and price; then the KiCad footprint it fits and the loading fee. One number alone also gives all price breaks and the datasheet link. Live JLCPCB data when API credentials are set, else the local catalogue.`,
    {
      lcsc_number: z
        .union([z.string(), z.array(z.string())])
        .describe("One LCSC number or a list, e.g. 'C25744' or ['C25744', 'C1525']"),
      quantity: z.number().optional().describe("Pieces to buy: also shows the price at it"),
    },
    async (args: any) => reply(await callKicadScript("get_jlcpcb_part", args)),
  );

  // Get JLCPCB database statistics
  server.tool(
    "get_jlcpcb_database_stats",
    "Get statistics about the local JLCPCB parts database",
    {},
    async () => {
      const result = await callKicadScript("get_jlcpcb_database_stats", {});
      if (result.success) {
        const stats = result.stats;
        return {
          content: [
            {
              type: "text",
              text:
                `JLCPCB Database Statistics:\n\n` +
                `Total parts: ${stats.total_parts.toLocaleString()}\n` +
                `Basic parts: ${stats.basic_parts.toLocaleString()} (free assembly)\n` +
                `Extended parts: ${stats.extended_parts.toLocaleString()} ($3 setup fee each)\n` +
                `In stock: ${stats.in_stock.toLocaleString()}\n` +
                `Database path: ${stats.db_path}`,
            },
          ],
        };
      }
      return {
        content: [
          {
            type: "text",
            text:
              `JLCPCB database not found or empty.\n\n` +
              `Run download_jlcpcb_database first to populate the database.`,
          },
        ],
      };
    },
  );

  // Suggest alternative parts
  server.tool(
    "suggest_jlcpcb_alternatives",
    `Parts that can replace a given one: same kind, value and package, ratings and tolerance at least as good, Basic first. For chips only the same part number with another ending. Example: {"lcsc_number": "C100572"}.
Reply: the part, then one line per alternative with the saving.`,
    {
      lcsc_number: z.string().describe("LCSC number of the part to replace"),
      limit: z.number().optional().default(5).describe("Number of alternatives listed"),
      quantity: z.number().optional().describe("Pieces to buy: prices are compared at it"),
    },
    async (args: any) => reply(await callKicadScript("suggest_jlcpcb_alternatives", args)),
  );
}
