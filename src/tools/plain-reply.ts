/** The backend's own text as the whole reply; a refusal is an error. */
export function reply(result: any) {
  const text = String(result?.message ?? (result?.success ? "Done." : "Unknown error"));
  return {
    content: [{ type: "text" as const, text }],
    ...(result?.success ? {} : { isError: true }),
  };
}
