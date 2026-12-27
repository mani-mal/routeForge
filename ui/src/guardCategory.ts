// Display only. A `sequence_classifier` reports the model's own generic labels;
// the stored and enforced category stays exactly `label_1` / `label_0`
// (block_categories and category_actions must use those names). This only
// makes the console line readable.
const DISPLAY: Record<string, string> = {
  label_1: "malicious (label_1)",
  label_0: "benign (label_0)",
};

export function categoryDisplay(category: string, layer?: string | null): string {
  return layer === "classifier" ? (DISPLAY[category] ?? category) : category;
}
