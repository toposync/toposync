import type { CompositionElement, ElementType, Main2DEffectTarget } from "@toposync/plugin-api";

export function effectTargetsFor(
  elements: CompositionElement[],
  elementTypesById: Record<string, ElementType>,
): Main2DEffectTarget[] {
  const out: Main2DEffectTarget[] = [];
  for (const element of elements) {
    const def = elementTypesById[element.type];
    if (!def?.getMain2DEffectTargets) continue;
    try {
      for (const target of def.getMain2DEffectTargets({ element, elements })) {
        if (!target?.id || !target.element) continue;
        out.push(target);
      }
    } catch (err) {
      console.warn(`[main2d:getMain2DEffectTargets:${element.type}]`, err);
    }
  }
  return out;
}
