import type { PipelineOperatorPanel } from "@toposync/plugin-api";

export type PanelProps = Parameters<PipelineOperatorPanel["render"]>[0];

export function configEditor({ editConfig, config, replaceConfig }: PanelProps): NonNullable<PanelProps["editConfig"]> {
  return editConfig ?? (updater => replaceConfig(updater(config)));
}

export function cameraOptions({ cameras = [] }: PanelProps) {
  const cameraSelectOptions = cameras
    .map(({ id, name }) => ({ value: id, label: name ? `${name} (${id})` : id }))
    .filter(option => option.value.length > 0)
    .sort((first, second) => first.label.localeCompare(second.label));
  return {
    camerasIndex: { cameras },
    cameraSelectOptions,
    cameraSelectOptionById: new Map(cameraSelectOptions.map(option => [option.value, option])),
  };
}
