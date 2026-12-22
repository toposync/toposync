const {test}=require('node:test'),assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),ts=require('typescript'),React=require('react');
const {renderToStaticMarkup}=require('react-dom/server');
const filename=path.resolve(__dirname,'../src/settings/CameraRecipeReview.tsx');
const labels = { exports: {} };
vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.resolve(__dirname,'../src/settings/visionModelCatalog.ts'),'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText, labels);
const context={exports:{},require:name=>name==='./visionModelCatalog'?labels.exports:name==='react'?{...React,useEffect:()=>{},useState:()=>[null,()=>{}]}:name==='react/jsx-runtime'?require(name):{}};
vm.runInNewContext(ts.transpileModule(fs.readFileSync(filename,'utf8'),{compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX}}).outputText,context);
const graph={nodes:[{id:'source',operator:'camera.source',config:{camera_id:'camera',source_id:'main'}},{id:'area',operator:'camera.area_occurrence',config:{area:{name:'Escada'},mode:'entry',categories:['cat'],minimum_duration_seconds:10}},{id:'notify',operator:'core.notify',config:{}}]};
test('recipe review handles actual area fields and defers unknown or malformed graphs to the full editor',()=>{
 const {supportsRecipeReview,createCameraRecipeReview}=context.exports;
 assert.equal(supportsRecipeReview(graph),true);
 for(const value of [null,{nodes:[null]},{nodes:[...graph.nodes,{operator:'external.unknown',config:{}}]}])assert.equal(supportsRecipeReview(value),false);
 const panel=createCameraRecipeReview({useI18n:()=>({locale:'pt-BR'})});
 const html=renderToStaticMarkup(panel.render(graph));
 assert.match(html,/Entrada · Escada/);assert.match(html,/gato/);assert.match(html,/10 s/);
 assert.match(html,/não comprova reconhecimento/);assert.doesNotMatch(html,/undefined|NaN/);
});

test("proximity review explains the saved distance and both image layers", () => {
  const { supportsRecipeReview, createCameraRecipeReview } = context.exports;
  const recipe = { nodes: [
    ...graph.nodes,
    { id: "cadence", operator: "core.velocity_throttle", config: {} },
    { id: "motion_region", operator: "camera.image_crop", config: { region_mode: "motion" } },
    { id: "detect", operator: "vision.detect", config: { categories: ["person", "cat", "car"] } },
    { id: "classes", operator: "core.category_gate", config: { mode: "include", categories: ["person", "cat"] } },
    { id: "group", operator: "vision.group_events", config: { mode: "proximity", group_distance_meters: 10 } },
    { id: "store", operator: "core.store_images", config: { input_artifact_name: "subject_crop" } },
    { id: "resize_scene", operator: "camera.image_resize", config: { input_artifact_name: "main" } },
    { id: "store_scene", operator: "core.store_images", config: { input_artifact_name: "main" } },
  ] };
  assert.equal(supportsRecipeReview(recipe), true);
  const panel = createCameraRecipeReview({ useI18n: () => ({ locale: "pt-BR" }) });
  const html = renderToStaticMarkup(panel.render(recipe));
  assert.match(html, /10 m/);
  assert.doesNotMatch(html, /undefined|NaN|carro/);
  assert.match(html, /cômodos diferentes/);
  assert.match(html, /cena e o recorte/);
  recipe.nodes.find(node => node.id === "group").config.group_distance_meters = 2.5;
  assert.match(renderToStaticMarkup(panel.render(recipe)), /2,5 m/);
});

test("the actual detector supplies area choices and unknown labels render as text", () => {
  const { readDetectionModelCatalog, observationCategoryLabel } = labels.exports;
  const source = { model_id: "other", availability: "available", classes: { labels: [" Box ", "box", "bicycle", "<b>"] } };
  const read = () => readDetectionModelCatalog({ status: { vision: { task_catalogs: { detection: { items: [source] } } } } })
    .find(item => item.modelId === "other").categories;
  assert.deepEqual(Array.from(read()), ["box", "bicycle", "<b>"]);
  assert.equal(observationCategoryLabel("bicycle", "pt-BR"), "bicicleta");
  assert.equal(observationCategoryLabel("box", "pt-BR"), "box");
  const recipe = JSON.parse(JSON.stringify(graph));
  recipe.nodes[1].config.categories = read();
  const panel = context.exports.createCameraRecipeReview({ useI18n: () => ({ locale: "pt-BR" }) });
  const html = renderToStaticMarkup(panel.render(recipe));
  assert.match(html, /box, bicicleta, &lt;b&gt;/);
  source.classes.labels = ["bad\nlabel"];
  assert.equal(read().length, 0);
  delete source.classes;
  assert.equal(read().length, 0);
});
