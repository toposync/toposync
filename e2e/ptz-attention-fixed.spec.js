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
