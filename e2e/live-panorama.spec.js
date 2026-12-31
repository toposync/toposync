const {test,expect}=require('@playwright/test');
const root='/api/cameras/live-panorama';
const artifact={id:'a'.repeat(32),revision:1,width:1600,height:800,image_url:'/fixture-panorama.svg',coverage_url:'/fixture-coverage.svg',crop:{u_start:.3,u_width:.4,v_start:.3,v_height:.4},crop_revision:2,created_at:"2026-09-19T01:35:49Z"};
const geometry={lens:{width:640,height:360,fx:400,fy:400,cx:319.5,cy:179.5,distortion:[]},panorama_to_camera:[[0,1,0],[0,0,-1],[1,0,0]]};
let controlBlocked,controls,sessions,observation,mode,sequence,identifier,currentArtifact,currentGeometry,physicalMode,motionEpoch,transientLocalizationMisses,lastIntentionError,observationTimes,presetPoints;
test.beforeEach(async({page})=>{
 controlBlocked=false;presetPoints=[];currentArtifact=artifact;currentGeometry=geometry;observationTimes=[];controls=[];sessions=0;observation=0;mode='aligned';physicalMode='IDLE';motionEpoch=0;transientLocalizationMisses=0;lastIntentionError=null;sequence=0;identifier='';
 await page.route('**/fixture-*.svg',route=>route.fulfill({contentType:'image/svg+xml',body:`<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="800"><rect width="1600" height="800" fill="${route.request().url().includes('coverage')?'white':'#adbccc'}"/><path d="M800 0V800M0 400H1600" stroke="#fff" stroke-width="2"/></svg>`}));
 const state=()=>({session_id:identifier,can_control:true,sequence,phase:mode,moving:mode==='moving',blocked:controlBlocked,commands:0,error:lastIntentionError});
 await page.route('**/api/cameras/live-panorama**',async route=>{
  const request=route.request(),path=new URL(request.url()).pathname.replace(/^\/ingress\/check/,''),body=request.postDataJSON();
  if(path===root)return route.fulfill({json:{choices:[{camera_id:'synthetic',camera_name:'Câmera sintética',source_id:'wide',source_name:'Grande angular',kind:'active',artifact:currentArtifact,reason:null,secondary_sources:process.env.TOPOSYNC_PHOTOGRAPH_FIXTURE?[]:[{id:'tele',name:'Fonte sintética secundária'}]}]}});
  if(path===root+'/sessions'){identifier=`session-${++sessions}`;sequence=0;return route.fulfill({json:state()});}
  if(path.endsWith('/points'))return route.fulfill({json:{points:presetPoints,reason:null}});
  if(path.endsWith('/observe')){observationTimes.push(Date.now());observation++;const missed=transientLocalizationMisses>0;if(missed)transientLocalizationMisses--;return route.fulfill({json:{...state(),phase:missed?'unlocalized':mode,status:!missed&&mode==='aligned'?'localized':'unlocalized',reason:mode==='error'?'panorama_visual_localization_failed':undefined,geometry:currentGeometry,epoch:body.epoch,observation_sequence:body.sequence}});}
  if(path.endsWith('/intent')){controls.push(body);if(body.sequence>sequence){sequence=body.sequence;mode='moving';}return route.fulfill({json:state()});}
  if(path.endsWith('/stop')){controls.push({stop:body.sequence});sequence=body.sequence;mode='localizing';return route.fulfill({json:state()});}
  return route.fulfill({json:state()});
 });
 await page.route('**/api/cameras/cameras/**/ptz/control-status**',route=>route.fulfill({json:{status:{move_status:physicalMode},control:{motion_epoch:motionEpoch,motion_state:physicalMode==='MOVING'?'moving':'stable',geometry_safe:physicalMode==='IDLE'}}}));
 await page.goto('/');await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
});
async function point(page,x=.5,y=.6){const box=await page.getByLabel('Panorama navegável',{exact:true}).boundingBox();return {x:box.x+box.width*x,y:box.y+box.height*y};}
async function enableCameraControl(page){
 await page.getByRole('button',{name:'Controlar câmera',exact:true}).click();
 await expect(page.getByRole('button',{name:'Sair do controle',exact:true})).toHaveAttribute('aria-pressed','true');
}
async function click(page,x,y){const p=await point(page,x,y);await page.mouse.click(p.x,p.y);}

test('notification focus uses only its panorama and restores the saved camera without issuing commands',async({page})=>{
 const saved={camera_id:'synthetic',camera_name:'Casa',source_id:'wide',source_name:'Geral',kind:'active',artifact,reason:null};
 const gate={...saved,camera_id:'gate',camera_name:'Acesso',artifact:{...artifact,id:'b'.repeat(32)}};
 const detail={...gate,source_id:'detail',artifact:{...artifact,id:'c'.repeat(32)},secondary_sources:[{id:'tele',name:'Teleobjetiva'}]};
 await page.route('**/api/cameras/live-panorama',route=>route.fulfill({json:{choices:[gate,detail,saved]}}));
 const suspensionRequests=[];
 await page.route('**/api/ptz-attention/cameras/*/suspension', route=>{
  const request=route.request();
  suspensionRequests.push([request.method(),new URL(request.url()).pathname.split('/').at(-2)]);
  return route.fulfill({json:{mode:'active',revision:1,server_time:Date.now()/1000,configured:true,can_control:true}});
 });
 const preference='toposync.livePanorama.reference';
 await page.evaluate(key=>localStorage.setItem(key,'a'.repeat(32)),preference);
 await page.goto('/?toolbar');
 await expect(page.locator('video[data-camera="synthetic"]')).toHaveCount(1);
 await expect(page.locator('button.mainSelectorButton')).toHaveText('Casa');
 const focus=origins=>page.evaluate(entries=>window.setNotificationCameraSources(
  entries && new Map(entries.map(([camera,sources])=>[camera,new Set(sources)]))),origins);
 await page.evaluate(key=>{
  window.preferenceWrites=[];
  const save=Storage.prototype.setItem;
  Storage.prototype.setItem=function(name,value){
   if(name===key)window.preferenceWrites.push(value);
   return save.call(this,name,value);
  };
 },preference);
 await focus([['missing',[]],['gate',['detail']]]);
 await expect(page.locator('video')).toHaveCount(1);
 await expect(page.locator('video')).toHaveAttribute('data-camera','gate');
 await expect(page.locator('video')).toHaveAttribute('data-source','detail');
 await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 await expect(page.locator('.mainSelectorButton')).toHaveText('Acesso');
 await expect(page.locator('button.mainSelectorButton')).toHaveCount(0);
 await expect(page.locator('.automationPauseControl')).toHaveCount(0);
 await expect(page.getByRole('button',{name:'Controlar câmera'})).toHaveCount(0);
 await click(page,.52,.60);
 expect(suspensionRequests.every(([,id])=>id!=='gate')).toBe(true);
 await focus([['gate',[]]]);
 await expect(page.locator('video')).toHaveAttribute('data-source','wide');
 for(const origins of [[['gate',['missing']]], [['missing',[]]], []]){
  await focus(origins);
  await expect(page.getByRole('status')).toHaveText(origins.length?'Não há vídeo ao vivo disponível para as fontes deste aviso.':'Este aviso não identifica uma câmera.');
  await expect(page.locator('video')).toHaveCount(0);
  await expect(page.locator('.mainSelectorButton,.automationPauseControl')).toHaveCount(0);
 }
 expect(await page.evaluate(()=>window.preferenceWrites)).toEqual([]);
 await focus(undefined);
 await expect(page.locator('video')).toHaveAttribute('data-camera','synthetic');
 await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 await expect(page.locator('button.mainSelectorButton')).toHaveText('Casa');
 await expect(page.locator('.automationPauseControl button')).toBeVisible();
 expect(suspensionRequests.at(-1)).toEqual(['GET','synthetic']);
 expect(suspensionRequests.every(([method])=>method==='GET')).toBe(true);
 expect(await page.evaluate(key=>localStorage.getItem(key),preference)).toBe('a'.repeat(32));
 expect(controls).toEqual([]);
});

test('shared navigation and floating panel gestures do not issue PT or optical zoom',async({page})=>{
 await enableCameraControl(page);
 const viewport=page.getByLabel('Panorama navegável',{exact:true}),initial=await viewport.getAttribute('data-viewport-zoom');
 const p=await point(page,.7,.65);await page.mouse.move(p.x,p.y);await page.mouse.wheel(0,-200);
 await expect.poll(()=>viewport.getAttribute('data-viewport-zoom')).not.toBe(initial);
 await page.mouse.down();await page.mouse.move(p.x+80,p.y+35,{steps:8});await page.mouse.up();
 const handle=page.getByLabel(/Mover Teleobjetiva/);await handle.focus();await page.keyboard.press('ArrowRight');
 const resize=page.getByRole('slider',{name:/Redimensionar Teleobjetiva/});await resize.focus();await page.keyboard.press('ArrowRight');await expect(resize).toHaveAttribute('aria-valuenow','340');
 await page.getByRole('button',{name:'Minimizar teleobjetiva'}).click();await expect(page.getByRole('button',{name:'Restaurar teleobjetiva'})).toBeVisible();
 await expect(page.locator('video[data-source="tele"]')).toHaveAttribute('data-active','false');
 await page.getByRole('button',{name:'Restaurar teleobjetiva'}).click();
 await expect(page.locator('video[data-source="tele"]')).toHaveAttribute('data-active','true');
 await expect(page.getByRole('button',{name:'Área útil',exact:true})).toHaveCount(0);
 await expect(page.getByRole('button',{name:'Integral',exact:true})).toHaveCount(0);
 expect(controls).toEqual([]);expect(observation).toBeGreaterThan(0);
});

test('retarget keeps the same decoder alive, drops projection, then requalifies',async({page})=>{
 await enableCameraControl(page);
 await page.locator('video[data-source="wide"]').evaluate(video=>video.dataset.identity='original');
 const time=await page.locator('video[data-source="wide"]').evaluate(video=>video.currentTime);
 await click(page,.55,.65);await expect(page.getByRole('status')).toHaveText('Movendo');
 const preview=page.getByLabel('Vídeo atual · Movendo',{exact:true});await expect(preview).toHaveCSS('opacity','1');
 await click(page,.65,.65);await click(page,.7,.6);
 await expect.poll(()=>controls.map(x=>x.sequence)).toEqual([1,2,3]);
 await expect.poll(()=>page.locator('video[data-source="wide"]').evaluate(video=>video.currentTime)).toBeGreaterThan(time+.3);
 await expect(page.locator('video[data-source="wide"]')).toHaveAttribute('data-identity','original');
 mode='aligned';await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 await page.screenshot({path:test.info().outputPath('synthetic-aligned.png')});
 await expect(page.getByRole('button',{name:'Parar movimento',exact:true})).toHaveCount(0);
 await click(page,.55,.65);await page.getByRole('button',{name:'Parar movimento',exact:true}).click();expect(controls.at(-1)).toEqual({stop:5});
});

test('a blocked executor rejects targets and local video loss preserves server control',async({page})=>{
 controlBlocked=true;mode='error';await expect(page.getByRole('status')).toHaveText('Controle indisponível');
 await click(page,.6,.6);expect(controls).toEqual([]);
 controlBlocked=false;mode='aligned';await page.getByRole('button',{name:'Reconectar',exact:true}).click();await expect.poll(()=>sessions).toBe(2);await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 await enableCameraControl(page);
 await page.locator('video[data-source="wide"]').evaluate(video=>{video.dispatchEvent(new Event('waiting'));video.dispatchEvent(new Event('stalled'));});
 await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 await click(page,.6,.65);
 await page.locator('video[data-source="wide"]').evaluate(video=>video.dispatchEvent(new Event('stalled')));
 await expect.poll(()=>controls.filter(x=>x.stop).length).toBe(0);
 await page.locator('video[data-source="wide"]').evaluate(video=>video.dispatchEvent(new Event('emptied')));
 await page.getByRole('button',{name:'Parar movimento',exact:true}).click();
 await expect.poll(()=>controls.map(x=>x.stop ?? x.sequence)).toEqual([1,2]);
 mode='aligned';await page.reload();await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');expect(sessions).toBe(3);
});

test('one localization miss does not blink a fresh visually compatible registration',async({page})=>{
 const before=observation;
 transientLocalizationMisses=1;
 await expect.poll(()=>observation).toBeGreaterThan(before);
 await page.waitForTimeout(100);
 expect(await page.getByRole('status').textContent()).toBe('Vídeo alinhado');
 expect(controls).toEqual([]);
 await expect.poll(()=>observation).toBeGreaterThan(before+1);
 await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
});

test('successive clicks reach the executor in order while browser localization is pending',async({page})=>{
 await enableCameraControl(page);
 mode='localizing';
 await expect(page.getByRole('status')).toHaveText('Localizando');
 await click(page,.55,.62);await click(page,.68,.64);
 await expect.poll(()=>controls.map(target=>target.sequence)).toEqual([1,2]);
 expect(controls[1].x).toBeGreaterThan(controls[0].x);
 await expect(page.getByRole('status')).toHaveText('Movendo');
});

test('external PTZ motion drops projection and relocalizes without issuing a command',async({page})=>{
 physicalMode='MOVING';
 await expect(page.getByRole('status')).toHaveText('Câmera em movimento externo');
 await expect(page.getByLabel('Vídeo atual · Câmera em movimento externo',{exact:true})).toHaveCSS('opacity','1');
 expect(controls).toEqual([]);
 physicalMode='IDLE';
 await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 expect(controls).toEqual([]);
});

test('an external session stop advances the next click and discards its old target',async({page})=>{
 await enableCameraControl(page);
 await click(page,.6,.65);
 await expect(page.getByRole('status')).toHaveText('Movendo');
 // An independent safety monitor stops the same session between UI requests.
 sequence=2;mode='localizing';
 await expect(page.getByRole('status')).toHaveText('Localizando');
 await expect(page.getByLabel('Destino desejado',{exact:true})).toHaveCount(0);
 mode='aligned';await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 await click(page,.65,.65);
 await expect(page.getByRole('status')).toHaveText('Movendo');
 expect(controls.map(value=>value.sequence)).toEqual([1,3]);
});

test('a completed external pulse invalidates its old registration between polls',async({page})=>{
 await enableCameraControl(page);
 await click(page,.6,.65);
 await expect.poll(()=>controls.length).toBe(1);
 mode='aligned';
 await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 await expect(page.getByLabel('Destino desejado',{exact:true})).toBeVisible();
 mode='localizing';motionEpoch++;
 await expect(page.getByLabel('Destino desejado',{exact:true})).toHaveCount(0);
 await expect(page.getByRole('status')).toHaveText('Localizando');
 mode='aligned';await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 expect(controls).toHaveLength(1);
});

test('reopening clears the old marker without replaying its target',async({page})=>{
 await enableCameraControl(page);
 mode='localizing';await expect(page.getByRole('status')).toHaveText('Localizando');
 await click(page,.6,.65);await expect(page.getByLabel('Destino desejado',{exact:true})).toBeVisible();
 await page.getByRole('button',{name:'Reconectar',exact:true}).click();
 await expect.poll(()=>sessions).toBe(2);
 await expect(page.getByLabel('Destino desejado',{exact:true})).toHaveCount(0);
 mode='aligned';await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 await expect(page.getByRole('button',{name:'Controlar câmera'})).toHaveAttribute('aria-pressed','false');
 await click(page,.6,.65);
 expect(controls.map(target=>target.stop ?? target.sequence)).toEqual([1,2]);
});

test('hidden document suspends players, localization and PTZ work, then resumes',async({page})=>{
 const before=observation;
 await page.evaluate(()=>{
  window.__hiddenObservationRequests=[];
  const original=window.fetch;
  window.fetch=(input,options)=>{if(String(input).includes('/observe')&&document.visibilityState==='hidden')window.__hiddenObservationRequests.push(String(input));return original(input,options);};
  Object.defineProperty(document,'visibilityState',{configurable:true,value:'hidden'});document.dispatchEvent(new Event('visibilitychange'));
 });
 await expect(page.locator('video[data-source="wide"]')).toHaveAttribute('data-active','false');
 await expect(page.locator('video[data-source="tele"]')).toHaveAttribute('data-active','false');
 await page.waitForTimeout(1800);
 // One request already in flight may reach the mock server after the visibility event.
 expect(observation).toBeLessThanOrEqual(before+1);
 expect(await page.evaluate(()=>window.__hiddenObservationRequests)).toEqual([]);
 await expect(page.getByRole('status')).toHaveText('Aguardando vídeo atual');
 expect(controls).toEqual([]);
 await page.evaluate(()=>{Object.defineProperty(document,'visibilityState',{configurable:true,value:'visible'});document.dispatchEvent(new Event('visibilitychange'));});
 await expect(page.locator('video[data-source="wide"]')).toHaveAttribute('data-active','true');
 await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
});

test('existing photograph uses the real spherical model and coverage in the renderer',async({page})=>{
 test.skip(!process.env.TOPOSYNC_PHOTOGRAPH_FIXTURE,'Opt-in local photographs; never required or committed to the repository.');
 const fs=require('fs');const data=JSON.parse(fs.readFileSync(process.env.TOPOSYNC_PHOTOGRAPH_FIXTURE,'utf8'));
 currentArtifact=data.artifact;currentGeometry=data.geometry;
 await page.route('**/fixture-panorama.png',route=>route.fulfill({path:data.panorama}));
 await page.route('**/fixture-coverage.png',route=>route.fulfill({path:data.coverage}));
 await page.route('**/fixture-photograph.jpg',route=>route.fulfill({path:data.photograph}));
 await page.addInitScript(size=>window.__photograph=size,{width:data.geometry.lens.width,height:data.geometry.lens.height});
 await page.reload();await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 await page.screenshot({path:test.info().outputPath('photograph-projection.png')});
 expect(controls).toEqual([]);
});

test('reconnect refreshes a replaced panorama instead of silently retaining the old reference',async({page})=>{
 currentArtifact={...artifact,id:'b'.repeat(32),crop_revision:3};
 await page.getByRole('button',{name:'Reconectar',exact:true}).click();
 await expect(page.getByLabel('Câmera e panorama')).toHaveCount(0);
 await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 expect(controls).toEqual([]);
});


test('a preview appearing during a panorama gesture does not steal its release',async({page})=>{
 await enableCameraControl(page);
 const p=await point(page,.15,.25);
 await page.mouse.move(p.x,p.y);await page.mouse.down();
 mode='localizing';
 await expect(page.getByRole('status')).toHaveText('Localizando');
 await page.mouse.up();
 await expect.poll(()=>controls.length).toBe(1);
 await expect(page.getByRole('status')).toHaveText('Movendo');
 // A gesture that starts on the raw preview remains a panel interaction.
 await page.getByLabel('Vídeo atual · Movendo',{exact:true}).locator('video').click();
 expect(controls).toHaveLength(1);
});

test('recovered alignment preserves a failed intention without claiming arrival',async({page})=>{
 await enableCameraControl(page);
 await click(page,.6,.65);
 await expect.poll(()=>controls.length).toBe(1);
 lastIntentionError='panorama_visual_localization_failed';mode='aligned';
 await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 await expect(page.getByRole('alert')).toContainText('O último apontamento não foi concluído');
 await expect(page.getByRole('status')).not.toContainText('Centro confirmado');
 expect(controls).toHaveLength(1);
});

test('brief localization misses retry fresh frames while persistent failure stays bounded',async({page})=>{
 const initial=observation;
 transientLocalizationMisses=2;
 await expect.poll(()=>observation).toBeGreaterThanOrEqual(initial+3);
 expect(observationTimes[initial+1]-observationTimes[initial]).toBeLessThan(500);
 expect(observationTimes[initial+2]-observationTimes[initial+1]).toBeLessThan(500);
 await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 transientLocalizationMisses=100;
 await expect(page.getByRole('status')).toHaveText('Alinhamento não confirmado');
 const before=observation;
 await page.waitForTimeout(1700);
 expect(observation-before).toBeLessThanOrEqual(3);
 expect(controls).toEqual([]);
});


test('preset markers remain discreet above video and use direct identity during movement',async({page})=>{
 await enableCameraControl(page);
 presetPoints=[{id:'b'.repeat(32),revision:7,name:'Portão',u:.55,v:.5},{id:'c'.repeat(32),revision:3,name:'Garagem',u:.65,v:.6}];
 const gate=page.getByRole('button',{name:'Ir para Portão',exact:true});
 await expect(gate).toBeVisible();
 const size=await gate.boundingBox();expect(size.width).toBeCloseTo(44,1);expect(size.height).toBeCloseTo(44,1);
 expect(await gate.evaluate(button=>getComputedStyle(button,'::after').width)).toBe('8px');
 await page.screenshot({path:test.info().outputPath('preset-markers-wide.png')});
 await gate.click();
 await expect.poll(()=>controls.length).toBe(1);
 expect(controls[0].point_id).toBe('b'.repeat(32));expect(controls[0].point_revision).toBe(7);
 await page.getByRole('button',{name:'Ir para Garagem',exact:true}).click();
 expect(controls.map(value=>value.sequence)).toEqual([1,2]);expect(controls[1].point_id).toBe('c'.repeat(32));
 await expect(page.getByRole('button',{name:'Parar movimento',exact:true})).toBeVisible();
});

test('preset marker keyboard focus and zoom preserve the target and hit area',async({page})=>{
 await enableCameraControl(page);
 presetPoints=[{id:'b'.repeat(32),revision:7,name:'Portão',u:.55,v:.5}];
 const gate=page.getByRole('button',{name:'Ir para Portão',exact:true});await expect(gate).toBeVisible();
 await page.getByRole('button',{name:'Ampliar visualização',exact:true}).click();
 expect((await gate.boundingBox()).width).toBeCloseTo(44,1);
 await gate.focus();await page.keyboard.press('Enter');
 await expect.poll(()=>controls.length).toBe(1);expect(controls[0].point_id).toBe('b'.repeat(32));
 await page.keyboard.press('Space');await expect.poll(()=>controls.length).toBe(2);
 expect(controls[1].point_id).toBe('b'.repeat(32));
});

test.describe('touch preset',()=>{
 test.use({hasTouch:true});
test('preset marker stays reachable on a small viewport',async({page})=>{
 await enableCameraControl(page);
 await page.setViewportSize({width:390,height:844});
 presetPoints=[{id:'b'.repeat(32),revision:7,name:'Portão',u:.5,v:.5}];
 await page.getByRole('button',{name:'Minimizar teleobjetiva'}).click();
 const gate=page.getByRole('button',{name:'Ir para Portão',exact:true});await expect(gate).toBeVisible();
 await page.screenshot({path:test.info().outputPath('preset-markers-small.png')});
 await gate.tap();await expect.poll(()=>controls.length).toBe(1);
 expect(controls[0].point_revision).toBe(7);
});

});


test('preset markers stay above floating video when a new target replaces movement',async({page})=>{
 await enableCameraControl(page);
 presetPoints=[{id:'b'.repeat(32),revision:7,name:'Sobre teleobjetiva',u:.475,v:.39},
  {id:'c'.repeat(32),revision:3,name:'Sobre prévia',u:.37,v:.42}];
 const first=page.getByRole('button',{name:'Ir para Sobre teleobjetiva',exact:true});await expect(first).toBeVisible();
 expect(await first.evaluate(button=>{const b=button.getBoundingClientRect();return document.elementFromPoint(b.x+b.width/2,b.y+b.height/2)===button;})).toBe(true);
 await first.click();await expect.poll(()=>controls.length).toBe(1);
 const second=page.getByRole('button',{name:'Ir para Sobre prévia',exact:true});
 await expect(page.getByLabel('Vídeo atual · Movendo',{exact:true})).toHaveCSS('opacity','1');
 expect(await second.evaluate(button=>{const b=button.getBoundingClientRect();return document.elementFromPoint(b.x+b.width/2,b.y+b.height/2)===button;})).toBe(true);
 await page.screenshot({path:test.info().outputPath('preset-markers-above-floating.png')});
 await second.click();expect(controls.map(value=>value.sequence)).toEqual([1,2]);
 expect(controls[1].point_id).toBe('c'.repeat(32));
});


test('preset markers wrap across the panorama seam without duplicating shortcuts',async({page})=>{
 currentArtifact={...artifact,crop:{u_start:.9,u_width:.2,v_start:.3,v_height:.4},crop_revision:3};
 presetPoints=[{id:'b'.repeat(32),revision:7,name:'Antes da costura',u:.98,v:.5},
  {id:'c'.repeat(32),revision:3,name:'Depois da costura',u:.02,v:.5}];
 await page.reload();await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 await enableCameraControl(page);
 const before=page.getByRole('button',{name:'Ir para Antes da costura',exact:true});
 const after=page.getByRole('button',{name:'Ir para Depois da costura',exact:true});
 await expect(before).toHaveCount(1);await expect(after).toHaveCount(1);
 const first=await before.boundingBox(),second=await after.boundingBox();
 expect(first.x).toBeLessThan(second.x);expect(first.width).toBeCloseTo(44,1);expect(second.width).toBeCloseTo(44,1);
 await page.screenshot({path:test.info().outputPath('preset-markers-seam.png')});
 await before.click();await expect.poll(()=>controls.length).toBe(1);
 await after.click();await expect.poll(()=>controls.length).toBe(2);
 expect(controls[0].x).toBeCloseTo(.98,5);expect(controls[1].x).toBeCloseTo(.02,5);
 expect(controls.map(value=>value.point_id)).toEqual(['b'.repeat(32),'c'.repeat(32)]);
});

for (const width of [1280,390]) {
 test(`English shortcuts and Stop preserve ingress paths at ${width}px`,async({page})=>{
  await page.setViewportSize({width,height:844});
  presetPoints=[{id:'b'.repeat(32),revision:7,name:'Gate',u:.5,v:.5}];
  await page.addInitScript(()=>{window.__TOPOSYNC_PUBLIC_BASE_PATH__='/ingress/check';});
  const requests=[];
  page.on('request',request=>{if(request.url().includes('/api/')||request.url().includes('/fixture-'))requests.push(new URL(request.url()).pathname);});
  await page.goto('/ingress/check/?language=en');
  await expect(page.getByRole('status')).toHaveText('Video aligned');
  await expect(page.getByLabel('Navigable panorama',{exact:true})).toBeVisible();
  await page.getByRole('button',{name:'Control camera',exact:true}).click();
  const gate=page.getByRole('button',{name:'Go to Gate',exact:true});
  await expect(gate).toBeVisible();
  await gate.focus();await page.keyboard.press('Enter');
  await expect.poll(()=>controls.length).toBe(1);
  expect(controls[0].point_id).toBe('b'.repeat(32));
  await expect(page.getByRole('status')).toHaveText('Moving');
  await page.screenshot({path:test.info().outputPath('english-ingress-moving.png')});
  await page.getByRole('button',{name:'Stop movement',exact:true}).click();
  expect(controls.at(-1)).toEqual({stop:2});
  mode='unlocalized';lastIntentionError='navigation_point_changed';
  await expect(page.getByRole('alert')).toContainText('The preset changed or needs revalidation.');
  await expect(page.getByRole('button',{name:'Reconnect',exact:true})).toBeVisible();
  await expect(page.locator('.livePanoramaFooter')).toContainText('Active reference');
  expect(requests.length).toBeGreaterThan(5);
  expect(requests.every(path=>path.startsWith('/ingress/check/'))).toBe(true);
  await expect(page.locator('body')).not.toContainText('ext.cameras.live_panorama.');
  await page.screenshot({path:test.info().outputPath('english-ingress-error.png')});
  mode='aligned';lastIntentionError=null;
  await expect(page.getByRole('status')).toHaveText('Video aligned');
  let rejections=0;
  await page.route('**/api/cameras/live-panorama/sessions/*/intent',route=>{
   rejections++;mode='unlocalized';lastIntentionError='navigation_point_changed';
   return route.fulfill({status:409,json:{detail:{code:'navigation_point_changed',message:'O preset mudou.'}}});
  });
  await gate.click();
  await expect.poll(()=>rejections).toBe(1);
  await expect(page.getByRole('alert')).toContainText('The preset changed or needs revalidation.');
 });
}

for (const savedFullImage of [false,true]) {
 test(`initial framing respects ${savedFullImage?'the explicitly saved full image':'photographed coverage'} without changing click coordinates`,async({page})=>{
  currentArtifact={...artifact,crop:{u_start:0,u_width:1,v_start:0,v_height:1},crop_revision:savedFullImage?2:1,
   coverage:{bounds_pixels:{left:640,top:400,right:1280,bottom:640}}};
  await page.reload();await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
  await page.getByRole('button',{name:'Minimizar teleobjetiva'}).click();
  expect(controls).toEqual([]);
  await page.screenshot({path:test.info().outputPath('initial-framing.png')});
  await enableCameraControl(page);
  await click(page,.5,.5);
  await expect.poll(()=>controls.length).toBe(1);
  expect(controls[0].x).toBeCloseTo(savedFullImage ? .5 : .6,4);
  expect(controls[0].y).toBeCloseTo(savedFullImage ? .5 : .65,4);
 });
}

test('camera movement requires opt-in again after focus, hide and resume',async({page})=>{
 const enter=page.getByRole('button',{name:'Controlar câmera',exact:true});
 const hide=hidden=>page.evaluate(value=>{
   Object.defineProperty(document,'visibilityState',{configurable:true,value:value?'hidden':'visible'});
   document.dispatchEvent(new Event('visibilitychange'));
 },hidden);
 await click(page,.5,.6);
 await expect(enter).toHaveAttribute('aria-pressed','false');
 expect(controls).toEqual([]);
 await enter.press('Enter');
 await click(page,.5,.6);
 await expect.poll(()=>controls.length).toBe(1);
 await hide(true);
 await expect.poll(()=>controls.at(-1)).toEqual({stop:2});
 mode='aligned';
 await hide(false);
 await expect(enter).toHaveAttribute('aria-pressed','false');
 await click(page,.5,.6);
 await enableCameraControl(page);
 await page.evaluate(()=>window.setNotificationCameraSources(new Map([['synthetic',new Set(['wide'])]])));
 await expect(page.locator('.livePanoramaReadOnly')).toBeVisible();
 await expect(page.locator('.livePanoramaControlMode,.livePanoramaPreset,.liveOpticalTrial')).toHaveCount(0);
 await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
 await click(page,.5,.6);
 await page.evaluate(()=>window.setNotificationCameraSources());
 await expect(enter).toHaveAttribute('aria-pressed','false');
 await click(page,.5,.6);
 expect(controls.map(c=>c.stop??c.sequence)).toEqual([1,2]);
});

test('suspension checks pause with the page and resume without a command',async({page})=>{
 const methods=[];
 await page.route('**/api/ptz-attention/cameras/*/suspension',route=>{
   methods.push(route.request().method());
   return route.fulfill({json:{mode:'active',revision:1,configured:true,can_control:true,server_time:Date.now()/1000}});
 });
 await page.goto('/?toolbar');
 await expect(page.locator('.automationPauseControl button')).toBeVisible();
 await page.evaluate(()=>window.dispatchEvent(new Event('pagehide')));
 const before=methods.length;
 await page.waitForTimeout(1250);
 expect(methods.length).toBe(before);
 await page.evaluate(()=>window.dispatchEvent(new Event('pageshow')));
 await expect.poll(()=>methods.length).toBeGreaterThan(before);
 expect(methods.every(method=>method==='GET')).toBe(true);
 expect(controls).toEqual([]);
});

test('compact panorama keeps control and reconnect visible while details remain keyboard accessible',async({page})=>{
 await page.route('**/api/ptz-attention/cameras/*/suspension',route=>
   route.fulfill({json:{mode:'active',revision:1,configured:true,can_control:true,server_time:Date.now()/1000}}));
 await page.goto('/?toolbar');
 const details=page.getByRole('button',{name:'Detalhes da panorâmica'});
 const control=page.getByRole('button',{name:'Controlar câmera'});
 const reconnect=page.getByRole('button',{name:'Reconectar'});
 for(const [width,height] of [[320,447],[720,320]]){
   await page.setViewportSize({width,height});
   await expect(page.getByRole('status')).toHaveText('Vídeo alinhado');
   for(const button of [details,control,reconnect]){
     await expect(button).toBeInViewport({ratio:1});
     const rect=await button.boundingBox();
     expect(Math.min(rect.height,rect.width)).toBeGreaterThanOrEqual(44);
   }
   if(width===320){
     const restore=page.getByRole('button',{name:'Restaurar teleobjetiva'});
     await expect(restore).toBeVisible();
     await expect(page.locator('video[data-source="tele"]')).toHaveAttribute('data-active','false');
     await restore.press('Enter');
     await expect(page.locator('video[data-source="tele"]')).toHaveAttribute('data-active','true');
     await page.getByRole('button',{name:'Minimizar teleobjetiva'}).press('Enter');
   }
   const toolbar=await page.locator('.overlayTopRight').boundingBox();
   const header=await page.locator('.livePanoramaControls').boundingBox();
   expect(header.y).toBeGreaterThanOrEqual(toolbar.y+toolbar.height);
   const footer=await page.locator('.livePanoramaFooter').boundingBox();
   expect(footer.height).toBeLessThan(70);
   await details.press('Enter');
   await expect(page.locator('.livePanoramaDetails')).toBeVisible();
   await details.press('Escape');
   await expect(page.locator('.livePanoramaDetails')).toBeHidden();
   await expect(details).toBeFocused();
 }
 expect(controls).toEqual([]);
});
