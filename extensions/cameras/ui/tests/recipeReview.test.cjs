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

test("review covers provider tracking, optional recording and local detection triggered by a signal", () => {
  const { createCameraRecipeReview } = context.exports;
  const panel = createCameraRecipeReview({ useI18n: () => ({ locale: "pt-BR" }) });
  const node = (operator, config = {}) => ({ id: operator, operator, config });
  const source = { camera_id: "one", source_id: "main", provider_id: "provider" };
  const recorder = node("core.record_occurrence", { notice: "none" });
  const tracking = { nodes: [
    node("camera.tracked_objects", { ...source, classes: ["person", "cat", "dog"] }),
    node("vision.tracked_object_activity"), node("camera.recording_reference"), recorder,
  ] };
  assert.equal(panel.supports(tracking), true);
  assert.equal(panel.supports({ nodes: [tracking.nodes[0], recorder] }), false);
  const html = renderToStaticMarkup(panel.render(tracking));
  assert.match(html, /sem captura de vídeo/);
  assert.match(html, /gato/);
  assert.match(html, /gravação da origem/);
  assert.doesNotMatch(html, /Prioridade do aviso|undefined|NaN/);
  const local = { nodes: [
    node("camera.event_gate", { ...source, signals: ["motion"], match: "any", fail_open: true }),
    node("camera.source", source), node("vision.detect", { categories: ["cat"] }),
    node("vision.filter_size", { min_long_px: 30, min_short_px: 10 }), node("camera.camera_mapping"),
    node("vision.track"), node("camera.frame_occurrence"), node("vision.activity_evidence"), recorder,
  ] };
  assert.equal(panel.supports(local), true);
  const review = renderToStaticMarkup(panel.render(local));
  assert.match(review, /motion/);
  assert.match(review, /30 px · 10 px/);
  assert.match(review, /mesmo se o sinal ficar indisponível/);
  assert.doesNotMatch(review, /Rastreamento na origem|undefined|NaN/);
});
