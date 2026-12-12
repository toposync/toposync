const { test, expect } = require("@playwright/test");
const { installPipelineEditorFixture, openPipelineEditor } = require("./fixtures/pipeline-editor");

for (const operator of ["core.filter", "camera.artifact_privacy"]) {
  test(`${operator} expression keeps pointer and keyboard focus while editing`, async ({ page }) => {
    const fixture = await installPipelineEditorFixture(page);
    fixture.pipeline.graph.nodes[1] = { id: "store", operator, config: { expression: "True" } };
    await page.route("**/api/pipelines/operators", route => route.fulfill({ json: {
      operators: ["camera.source", operator].map(id => ({
        id, description: id, inputs: id === "camera.source" ? [] : [{ name: "in", type: "frame" }],
        outputs: [{ name: "out", type: "frame" }], capabilities: [], defaults: {},
        config_schema: {}, share_strategy: "never",
      })),
    } }));
    const expressions = [];
    await page.route("**/api/pipelines/filter-expression/validate", route => {
      expressions.push(route.request().postDataJSON().expression);
      return route.fulfill({ json: { ok: true } });
    });
    await openPipelineEditor(page);
    await page.locator('.react-flow__node[data-id="store"]').click();
    const editor = page.locator(".pipelinesFilterExpressionEditor");
    const input = editor.getByRole("textbox");
    await expect(input).toHaveAttribute("aria-label", /.+/);

    // Clicking rendered code must not activate Monaco's readonly IME textarea.
    await editor.locator(".view-lines").click();
    await expect(input).toBeFocused();
    await page.keyboard.press("ControlOrMeta+A");
    await page.keyboard.type("False");
    await expect.poll(() => expressions.at(-1)).toBe("False");
    await expect(input).toBeFocused();

    // Enter via native Tab navigation from the preceding control.
    await input.evaluate(element => {
      const controls = [...document.querySelectorAll("button, input, select, textarea, a[href], [tabindex]")]
        .filter(control => control.tabIndex >= 0 && !control.matches(":disabled") && control.getClientRects().length);
      controls[controls.indexOf(element) - 1].focus();
    });
    await page.keyboard.press("Tab");
    await expect(input).toBeFocused();
    await page.keyboard.press("ControlOrMeta+A");
    await page.keyboard.type("True and False");
    await expect.poll(() => expressions.at(-1)).toBe("True and False");
    await page.keyboard.type("x");
    await page.keyboard.press("Backspace");
    await expect.poll(() => expressions.at(-1)).toBe("True and False");
    await expect(input).toBeFocused();

    await page.getByRole("button", { name: /^(Save|Salvar)$/ }).click();
    await expect.poll(() => fixture.saves.length).toBe(1);
    expect(fixture.saves[0].graph.nodes.find(node => node.id === "store").config.expression).toBe("True and False");
    expect(fixture.unexpected).toEqual([]);
  });
}
