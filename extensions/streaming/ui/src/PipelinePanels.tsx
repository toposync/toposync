import React from "react";
import { PipelinesNumberInput } from "../../../../frontend/packages/pipeline-ui/PipelinesNumberInput";
import { configEditor, type PanelProps } from "../../../../frontend/packages/pipeline-ui/panel";

function demandGateScope(config: Record<string, unknown>): "transmission" | "output" {
  const raw = String((config as any).demand_scope ?? "").trim().toLowerCase();
  if (raw === "output") return "output";
  if (raw === "transmission" || raw === "auto") return "transmission";
  const outputId = String((config as any).output_id ?? "").trim();
  const qualityProfileId = String((config as any).quality_profile_id ?? "").trim();
  return outputId || qualityProfileId ? "output" : "transmission";
}

export function DemandGateConfigCard(props: PanelProps) {
  const { config, showAdvanced, i18n } = props;
  const onUpdateConfig = configEditor(props);
  const { t } = i18n.useI18n();
  const scope = demandGateScope(config);
  const transmissionId = String((config as any).transmission_id ?? "").trim();
  const outputId = String((config as any).output_id ?? "").trim();
  const qualityProfileId = String((config as any).quality_profile_id ?? "").trim();
  const pollIntervalRaw = Number((config as any).poll_interval_ms ?? 500);
  const pollIntervalMs = Number.isFinite(pollIntervalRaw) ? Math.max(100, Math.min(10_000, Math.round(pollIntervalRaw))) : 500;
  const failOpen = Boolean((config as any).fail_open ?? true);

  return (
    <div className="pipelinesOperatorConfigCard">
      <div className="pipelinesStepHint">
        {t(
          "core.ui.pipelines.panels.demand_gate.summary",
          {},
          "Starts the next step only while this transmission has viewers or active demand.",
        )}
      </div>
      <div className="pipelinesStepHint">
        {scope === "output"
          ? t("core.ui.pipelines.panels.demand_gate.scope_hint.output", {}, "Advanced: demand is restricted to one output.")
          : t("core.ui.pipelines.panels.demand_gate.scope_hint.transmission", {}, "Automatic: any viewer of the connected transmission opens the gate.")}
      </div>

      {showAdvanced ? (
        <>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.demand_gate.scope", {}, "Demand scope")}</span>
            <select
              className="pipelinesSelect"
              value={scope}
              onChange={(event) => {
                const nextScope = String(event.target.value || "transmission") === "output" ? "output" : "transmission";
                onUpdateConfig((prev) => {
                  const next = { ...prev, demand_scope: nextScope };
                  if (nextScope !== "output") {
                    (next as any).output_id = "";
                    (next as any).quality_profile_id = "";
                  }
                  return next;
                });
              }}
            >
              <option value="transmission">
                {t("core.ui.pipelines.panels.demand_gate.scope.transmission", {}, "Any viewer of this transmission")}
              </option>
              <option value="output">
                {t("core.ui.pipelines.panels.demand_gate.scope.output", {}, "Specific output")}
              </option>
            </select>
          </label>

          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.demand_gate.transmission_id", {}, "Transmission ID")}</span>
            <input
              className="pipelinesInput"
              type="text"
              value={transmissionId}
              placeholder={t("core.ui.pipelines.panels.demand_gate.transmission_id_placeholder", {}, "managed automatically")}
              onChange={(event) => onUpdateConfig((prev) => ({ ...prev, transmission_id: String(event.target.value || "").trim() }))}
            />
          </label>

          {scope === "output" ? (
            <>
              <label className="pipelinesLabel">
                <span>{t("core.ui.pipelines.panels.demand_gate.output_id", {}, "Output ID")}</span>
                <input
                  className="pipelinesInput"
                  type="text"
                  value={outputId}
                  placeholder={t("core.ui.pipelines.panels.demand_gate.output_id_placeholder", {}, "hls_output_id")}
                  onChange={(event) => onUpdateConfig((prev) => ({ ...prev, output_id: String(event.target.value || "").trim() }))}
                />
              </label>
              <label className="pipelinesLabel">
                <span>{t("core.ui.pipelines.panels.demand_gate.quality_profile_id", {}, "Quality profile ID")}</span>
                <input
                  className="pipelinesInput"
                  type="text"
                  value={qualityProfileId}
                  placeholder={t("core.ui.pipelines.panels.demand_gate.quality_profile_id_placeholder", {}, "quality_profile_id")}
                  onChange={(event) =>
                    onUpdateConfig((prev) => ({ ...prev, quality_profile_id: String(event.target.value || "").trim() }))
                  }
                />
              </label>
            </>
          ) : null}

          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.demand_gate.poll_interval_ms", {}, "Polling interval (ms)")}</span>
            <PipelinesNumberInput
              className="pipelinesInput"
              min={100}
              max={10_000}
              step={100}
              value={pollIntervalMs}
              onChange={(value) => {
                const normalized = Number.isFinite(value) ? Math.max(100, Math.min(10_000, Math.round(value))) : 500;
                onUpdateConfig((prev) => ({ ...prev, poll_interval_ms: normalized }));
              }}
            />
          </label>

          <label className="pipelinesLabel pipelinesCheckboxRow">
            <input
              type="checkbox"
              checked={failOpen}
              onChange={(event) => onUpdateConfig((prev) => ({ ...prev, fail_open: event.target.checked }))}
            />
            <span>{t("core.ui.pipelines.panels.demand_gate.fail_open", {}, "Fail open if demand cannot be checked")}</span>
          </label>
          <div className="pipelinesStepHint">
            {t(
              "core.ui.pipelines.panels.demand_gate.advanced_hint",
              {},
              "Leave the scope automatic unless you intentionally want this gate to follow one technical stream output.",
            )}
          </div>
        </>
      ) : null}
    </div>
  );
}

export function PublishVideoConfigCard(props: PanelProps) {
  const { config, showAdvanced, i18n } = props;
  const onUpdateConfig = configEditor(props);
  const { t } = i18n.useI18n();
  const transmissionId = String((config as any).transmission_id ?? "").trim();
  const publicationEnabled = Boolean((config as any).publication_enabled ?? !transmissionId);
  const publicationLiveViewLabel = String((config as any).publication_live_view_label ?? "");
  const publicationVariantId = String((config as any).publication_variant_id ?? "").trim();
  const publicationVariantLabel = String(
    (config as any).publication_variant_label ?? (config as any).publication_label ?? "",
  );
  const publicationRoleRaw = String((config as any).publication_role ?? "custom").trim().toLowerCase();
  const publicationRole = ["main", "sub", "zoom", "custom"].includes(publicationRoleRaw) ? publicationRoleRaw : "custom";
  const publicationQualityProfileId = String((config as any).publication_quality_profile_id ?? "").trim();
  const publicationShowInDashboard = Boolean((config as any).publication_show_in_dashboard ?? true);
  const publicationShowInHomeAssistant = Boolean((config as any).publication_show_in_home_assistant ?? false);
  const resizeModeRaw = String((config as any).resize_mode ?? "contain").trim().toLowerCase();
  const resizeMode = resizeModeRaw === "none" ? "none" : "contain";
  const bypassModeRaw = String((config as any).bypass_mode ?? "auto").trim().toLowerCase();
  const bypassMode = bypassModeRaw === "force_on" || bypassModeRaw === "force_off" ? bypassModeRaw : "auto";
  const writerPriorityRaw = Number((config as any).writer_priority ?? 0);
  const writerPriority = Number.isFinite(writerPriorityRaw) ? writerPriorityRaw : 0;
  const roleFallbackLabel =
    publicationRole === "main"
      ? t("core.ui.pipelines.panels.publish_video.publication_role.main", {}, "Principal")
      : publicationRole === "sub"
        ? t("core.ui.pipelines.panels.publish_video.publication_role.sub", {}, "Baixa resolução")
        : publicationRole === "zoom"
          ? t("core.ui.pipelines.panels.publish_video.publication_role.zoom", {}, "Zoom")
          : t("core.ui.pipelines.panels.publish_video.publication_role.custom", {}, "Personalizada");

  return (
    <div className="pipelinesOperatorConfigCard">
      <label className="pipelinesLabel pipelinesCheckboxRow">
        <input
          type="checkbox"
          checked={publicationEnabled}
          onChange={(event) => {
            const checked = event.target.checked;
            onUpdateConfig((prev) => ({
              ...prev,
              publication_enabled: checked,
              publication_role: String((prev as any).publication_role || "custom").trim() || "custom",
              publication_variant_label: String(
                (prev as any).publication_variant_label || (prev as any).publication_label || "",
              ).trim(),
              publication_label: String((prev as any).publication_variant_label || (prev as any).publication_label || "").trim(),
              transmission_id: checked ? "" : String((prev as any).transmission_id || "").trim(),
            }));
          }}
        />
        <span>{t("core.ui.pipelines.panels.publish_video.publication_enabled", {}, "Publicar este vídeo")}</span>
      </label>

      {publicationEnabled ? (
        <>
          <div className="pipelinesStepHint">
            {t(
              "core.ui.pipelines.panels.publish_video.publication_hint",
              {},
              "O Toposync gera a transmissão técnica, a variante e os outputs necessários quando o fluxo é salvo.",
            )}
          </div>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.publish_video.publication_live_view_label", {}, "Nome da transmissão")}</span>
            <input
              className="pipelinesInput"
              type="text"
              value={publicationLiveViewLabel}
              placeholder={t("core.ui.pipelines.panels.publish_video.publication_live_view_label_placeholder", {}, "Garagem tratada")}
              onChange={(event) => {
                onUpdateConfig((prev) => ({ ...prev, publication_live_view_label: String(event.target.value || "") }));
              }}
            />
          </label>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.publish_video.publication_variant_label", {}, "Nome da variante")}</span>
            <input
              className="pipelinesInput"
              type="text"
              value={publicationVariantLabel}
              placeholder={roleFallbackLabel}
              onChange={(event) => {
                const nextValue = String(event.target.value || "");
                onUpdateConfig((prev) => ({
                  ...prev,
                  publication_variant_label: nextValue,
                  publication_label: nextValue,
                }));
              }}
            />
          </label>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.publish_video.publication_role", {}, "Papel")}</span>
            <select
              className="pipelinesSelect"
              value={publicationRole}
              onChange={(event) => {
                onUpdateConfig((prev) => ({ ...prev, publication_role: String(event.target.value || "custom") }));
              }}
            >
              <option value="main">{t("core.ui.pipelines.panels.publish_video.publication_role.main", {}, "Principal")}</option>
              <option value="sub">{t("core.ui.pipelines.panels.publish_video.publication_role.sub", {}, "Baixa resolução")}</option>
              <option value="zoom">{t("core.ui.pipelines.panels.publish_video.publication_role.zoom", {}, "Zoom")}</option>
              <option value="custom">{t("core.ui.pipelines.panels.publish_video.publication_role.custom", {}, "Personalizada")}</option>
            </select>
          </label>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.publish_video.publication_variant_id", {}, "Chave da variante")}</span>
            <input
              className="pipelinesInput"
              type="text"
              value={publicationVariantId}
              placeholder={t("core.ui.pipelines.panels.publish_video.publication_variant_id_placeholder", {}, "automatico")}
              onChange={(event) => {
                onUpdateConfig((prev) => ({ ...prev, publication_variant_id: String(event.target.value || "") }));
              }}
            />
          </label>
          <div className="pipelinesStepHint">
            {t(
              "core.ui.pipelines.panels.publish_video.publication_variant_id_hint",
              {},
              "Deixe em branco para gerar uma chave estável pelo papel. Use a mesma transmissão com papéis diferentes para agrupar principal, baixa resolução e zoom.",
            )}
          </div>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.publish_video.publication_quality", {}, "Perfil de saída")}</span>
            <select
              className="pipelinesSelect"
              value={publicationQualityProfileId}
              onChange={(event) => {
                onUpdateConfig((prev) => ({ ...prev, publication_quality_profile_id: String(event.target.value || "") }));
              }}
            >
              <option value="">{t("core.ui.pipelines.panels.publish_video.publication_quality.auto", {}, "Automático pelo papel")}</option>
              <option value="quad_grid">{t("core.ui.pipelines.panels.publish_video.publication_quality.quad_grid", {}, "Grade leve")}</option>
              <option value="stable_apple_tv">{t("core.ui.pipelines.panels.publish_video.publication_quality.stable", {}, "Estável")}</option>
              <option value="fullscreen_quality">{t("core.ui.pipelines.panels.publish_video.publication_quality.fullscreen", {}, "Tela cheia")}</option>
              <option value="diagnostic_low">{t("core.ui.pipelines.panels.publish_video.publication_quality.diagnostic", {}, "Diagnóstico")}</option>
            </select>
          </label>
          <label className="pipelinesLabel pipelinesCheckboxRow">
            <input
              type="checkbox"
              checked={publicationShowInDashboard}
              onChange={(event) => {
                onUpdateConfig((prev) => ({ ...prev, publication_show_in_dashboard: event.target.checked }));
              }}
            />
            <span>{t("core.ui.pipelines.panels.publish_video.publication_dashboard", {}, "Aparecer no dashboard")}</span>
          </label>
          <label className="pipelinesLabel pipelinesCheckboxRow">
            <input
              type="checkbox"
              checked={publicationShowInHomeAssistant}
              onChange={(event) => {
                onUpdateConfig((prev) => ({ ...prev, publication_show_in_home_assistant: event.target.checked }));
              }}
            />
            <span>{t("core.ui.pipelines.panels.publish_video.publication_home_assistant", {}, "Exportar para Home Assistant")}</span>
          </label>
        </>
      ) : showAdvanced ? (
        <>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.publish_video.transmission", {}, "Transmission técnica")}</span>
            <input
              className="pipelinesInput"
              type="text"
              value={transmissionId}
              placeholder={t("core.ui.pipelines.panels.publish_video.transmission_placeholder", {}, "uso avançado")}
              onChange={(event) => {
                onUpdateConfig((prev) => ({ ...prev, transmission_id: String(event.target.value || "").trim() }));
              }}
            />
          </label>
          <div className="pipelinesStepHint">
            {t(
              "core.ui.pipelines.panels.publish_video.transmission_hint",
              {},
              "Campo técnico para diagnóstico. No fluxo normal, deixe Publicar este vídeo ativo e o reconciliador gerará o ID interno.",
            )}
          </div>
        </>
      ) : null}

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.publish_video.resize_mode")}</span>
        <select
          className="pipelinesSelect"
          value={resizeMode}
          onChange={(event) => {
            const nextValue = String(event.target.value || "contain").trim().toLowerCase();
            onUpdateConfig((prev) => ({ ...prev, resize_mode: nextValue === "none" ? "none" : "contain" }));
          }}
        >
          <option value="contain">{t("core.ui.pipelines.panels.publish_video.resize_mode.contain")}</option>
          <option value="none">{t("core.ui.pipelines.panels.publish_video.resize_mode.none")}</option>
        </select>
      </label>
      <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.publish_video.resize_mode_hint")}</div>

      <label className="pipelinesLabel">
        <span>{t("core.ui.pipelines.panels.publish_video.bypass_mode")}</span>
        <select
          className="pipelinesSelect"
          value={bypassMode}
          onChange={(event) => {
            const nextValue = String(event.target.value || "auto").trim().toLowerCase();
            onUpdateConfig((prev) => ({
              ...prev,
              bypass_mode: nextValue === "force_on" || nextValue === "force_off" ? nextValue : "auto",
            }));
          }}
        >
          <option value="auto">{t("core.ui.pipelines.panels.publish_video.bypass_mode.auto")}</option>
          <option value="force_off">{t("core.ui.pipelines.panels.publish_video.bypass_mode.force_off")}</option>
          {showAdvanced ? <option value="force_on">{t("core.ui.pipelines.panels.publish_video.bypass_mode.force_on")}</option> : null}
        </select>
      </label>

      {showAdvanced ? (
        <>
          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.publish_video.writer_priority")}</span>
            <PipelinesNumberInput
              className="pipelinesInput"
              min={-100}
              max={100}
              step={1}
              value={writerPriority}
              onChange={(nextValue) => {
                const normalized = Number.isFinite(nextValue) ? Math.max(-100, Math.min(100, Math.round(nextValue))) : 0;
                onUpdateConfig((prev) => ({ ...prev, writer_priority: normalized }));
              }}
            />
          </label>
          <div className="pipelinesStepHint">{t("core.ui.pipelines.panels.publish_video.writer_priority_hint")}</div>
        </>
      ) : null}
    </div>
  );
}
