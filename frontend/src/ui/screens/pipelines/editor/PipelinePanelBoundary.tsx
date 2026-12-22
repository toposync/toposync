import React from "react";
import { i18n } from "../../../../util/i18n";

function RenderPanel({ render }: { render: () => React.ReactNode }) {
  return <>{render()}</>;
}

// Invoke the renderer below the boundary so a synchronous throw is isolated too.
export class PipelinePanelBoundary extends React.Component<
  { render: () => React.ReactNode }, { failed: boolean }
> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    if (!this.state.failed) return <RenderPanel render={this.props.render} />;
    return <div className="pipelinesStepHint" role="alert">
      {i18n.t("core.ui.pipelines.editor.step.panel_failed")}{" "}
      <button type="button" className="button" onClick={() => this.setState({ failed: false })}>
        {i18n.t("core.ui.pipelines.editor.step.retry_panel")}
      </button>
    </div>;
  }
}
