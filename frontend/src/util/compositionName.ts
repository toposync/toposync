import type { Locale } from "./i18n";

type CompositionLabel = {
  name: string;
  meta?: Record<string, unknown>;
  default_name_key?: string | null;
};

/** The label is for display only. Never infer a default from a user's text. */
export function compositionDisplayName(item: CompositionLabel, locale: Locale): string {
  const key = item.default_name_key ?? item.meta?.default_name_key;
  if (key === "ground" && item.name === "Térreo") {
    return locale === "pt-BR" ? "Térreo" : "Ground floor";
  }
  return item.name;
}
