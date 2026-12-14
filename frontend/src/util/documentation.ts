import type { Locale } from "./i18n";

const guides = {
  firstSteps: "first-steps/",
  installation: "installation/choose-your-installation/",
};

export function documentationUrl(locale: Locale, guide: keyof typeof guides): string {
  const prefix = locale === "pt-BR" ? "/pt-BR" : "";
  return `https://docs.toposync.com${prefix}/docs/${guides[guide]}`;
}
