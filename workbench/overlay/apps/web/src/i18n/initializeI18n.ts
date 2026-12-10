import { initializeGT } from "gt-react";

import { DEFAULT_LOCALE, SUPPORTED_LOCALES } from "./locales";
import retiredUpstreamMessages from "./retiredUpstreamMessages.json";

// English is the source text, so it never loads a chunk.
async function loadTranslations(locale: string): Promise<unknown> {
  if (locale === DEFAULT_LOCALE) return {};
  const [upstream, autoloop] = await Promise.all([
    import(`./translations/${locale}.json`),
    import(`./autoloop/${locale}.json`),
  ]);
  const catalog: Record<string, unknown> = { ...upstream.default, ...autoloop.default };
  for (const key of Object.keys(retiredUpstreamMessages)) delete catalog[key];
  return catalog;
}

/** Sets up GT's singletons. `<I18nProvider>` names the locale and GT loads its catalog. */
export function initializeI18n(): void {
  initializeGT({
    defaultLocale: DEFAULT_LOCALE,
    locales: [...SUPPORTED_LOCALES],
    loadTranslations,
  });
}
