const {test,expect}=require('@playwright/test');
async function fixture(page,language='pt-BR'){
 const requests=[];
 await page.route('**/api/ptz-attention/**',route=>{
  const request=route.request();requests.push({url:request.url(),method:request.method()});
  const path=new URL(request.url()).pathname;
  const body=path.endsWith('/profiles')?{profiles:[{id:'fixed',name:'Atenção fixa',mode:'shadow',panorama_element_id:'panorama',border_grace_seconds:3,interior_grace_seconds:12,close_grace_seconds:8}]}:
   path.endsWith('/status')?{devices:[]}:{cameras:[],permissions:{configure:true,control:false}};
  return route.fulfill({contentType:'application/json',body:JSON.stringify(body)});
 });
 await page.goto('/ingress/check/?language='+language);
 await expect(page.getByRole('combobox').first()).toHaveValue('fixed');
 await expect(page.getByRole('spinbutton')).toHaveCount(3);
 await expect(page.getByRole('spinbutton').nth(1)).toHaveValue('12');
 return requests;
}
for(const language of ['pt-BR','en'])test(`fixed hold configuration inherits and overrides in ${language}`,async({page},info)=>{
 const requests=await fixture(page,language);
 const interior=page.getByRole('spinbutton').nth(1);
 await interior.focus();await interior.fill('17');await interior.press('Tab');
 await expect.poll(()=>page.evaluate(()=>window.__operatorConfig.hold_after_interior_seconds)).toBe(17);
 await page.screenshot({path:info.outputPath('fixed-hold-override-'+language+'.png'),fullPage:true});
 const reset=page.getByRole('button',{name:language==='en'?'Use profile timing':'Usar tempos do perfil'});
 if(language==='pt-BR'){await reset.focus();await reset.press('Enter');}else await reset.click();
 await expect(interior).toHaveValue('12');
 await expect.poll(()=>page.evaluate(()=>window.__operatorConfig.hold_after_interior_seconds)).toBeNull();
 await page.screenshot({path:info.outputPath('fixed-hold-'+language+'.png'),fullPage:true});
 expect(requests.every(item=>item.url.includes('/ingress/check/api/')&&item.method==='GET')).toBe(true);
});
test('fixed hold configuration stays usable by touch on a small viewport',async({browser},info)=>{
 const context=await browser.newContext({viewport:{width:390,height:844},hasTouch:true});
 const page=await context.newPage();await fixture(page);
 await page.getByRole('spinbutton').nth(0).tap();await page.getByRole('spinbutton').nth(0).fill('5');
 await page.getByRole('button',{name:'Usar tempos do perfil'}).tap();
 await expect(page.getByRole('spinbutton').nth(0)).toHaveValue('3');
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
 await page.screenshot({path:info.outputPath('fixed-hold-small.png'),fullPage:true});
 await context.close();
});

for(const qualification of ['qualified','pending','ambiguous','wrong-source','legacy','service-missing'])test(`panorama-only direct configuration: ${qualification}`,async({page},info)=>{
 const requests=[];
 const mapping={composition_id:'yard',composition_name:'Quintal panorâmico',element_id:'camera-element',source_id:qualification==='wrong-source'?'other':'wide',applies:!['legacy','service-missing'].includes(qualification),ready:true,attention_qualified:qualification!=='pending',reason:''};
 const camera={id:'camera',name:'Câmera panorâmica',enabled:true,actuator_id:'camera',control_source_id:'wide',sources:[{id:'wide',name:'Principal',role:'main',kind:'video',enabled:true,has_ptz:true}],
  views:['wrong-source','legacy','service-missing'].includes(qualification)?[{composition_id:'yard',composition_name:'Vista antiga',pose_bound:true,quality:'ready',compatible_source_ids:['wide'],compatible_roles:['main']}]:[],
  panorama_mappings:qualification==='ambiguous'?[mapping,{...mapping,element_id:'second-element'}]:[mapping]};
 await page.route('**/api/ptz-attention/**',route=>{
  const request=route.request();requests.push(request.method());
  const body=new URL(request.url()).pathname.endsWith('/profiles')?{profiles:[]}:{cameras:[camera],permissions:{configure:true,control:true},services:{'cameras.control.snapshot':true,'cameras.panorama.get_active':qualification!=='service-missing'}};
  return route.fulfill({json:body});
 });
 await page.goto('/ingress/check/');
 await page.getByRole('combobox').first().selectOption('');
 await expect.poll(()=>page.evaluate(()=>window.__operatorConfig.profile_id)).toBe('');
 await page.locator('summary').click();
 await page.getByRole('combobox',{name:'Câmera PTZ',exact:true}).selectOption('camera');
 await page.getByRole('combobox',{name:'Fonte de controle PTZ',exact:true}).selectOption('wide');
 const composition=page.getByRole('combobox',{name:'Composição calibrada',exact:true});
 if(qualification==='wrong-source'){
  await expect(composition.locator('option')).toHaveCount(1);
 }else{
  await expect(composition.locator('option[value="yard"]')).toHaveCount(1);
  await composition.selectOption('yard');
  await page.getByRole('checkbox',{name:/Confirmo que tracking nativo/}).check();
  if(qualification==='service-missing'){
   await expect(page.locator('.pipelinesInlineError')).toContainText('está indisponível');
  }else if(qualification==='qualified'||qualification==='legacy'){
   await expect(page.locator('.pipelinesInlineError')).toHaveCount(0);
   await expect(page.getByText(qualification==='legacy'?'Após o evento, a câmera retorna à primeira vista calibrada desta composição.':'A origem de retorno vem da ida e volta verificada da panorâmica selecionada.',{exact:true})).toBeVisible();
  }else{
   await expect(page.locator('.pipelinesInlineError')).toContainText('qualificação física');
   await expect(page.getByText('A origem de retorno vem da ida e volta verificada da panorâmica selecionada.',{exact:true})).toHaveCount(0);
  }
  await expect.poll(()=>page.evaluate(()=>window.__operatorConfig.composition_id)).toBe('yard');
 }
 expect(requests.every(method=>method==='GET')).toBe(true);
 await page.screenshot({path:info.outputPath('direct-'+qualification+'.png'),fullPage:true});
});
