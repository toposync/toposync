// Real operator panel and product styles; all service responses are synthetic.
import React, {useState} from 'react';
import {createRoot} from 'react-dom/client';
import {createPtzAttentionRequestOperatorPanel} from '../../../extensions/ptz_attention/ui/src/operators/PtzAttentionRequestPanel';
import {ptzAttentionTranslations} from '../../../extensions/ptz_attention/ui/src/translations';
import {installPtzAttentionStyles} from '../../../extensions/ptz_attention/ui/src/styles';
import '../../../frontend/src/ui/styles/tokens.base.css';
import '../../../frontend/src/ui/styles/tokens.theme.topo-night.css';
import '../../../frontend/src/ui/styles.css';
const language=new URLSearchParams(location.search).get('language')==='en'?'en':'pt-BR';
const strings=ptzAttentionTranslations[language];
const api={fetch:(path:string,options?:RequestInit)=>fetch('/ingress/check'+path,options)};
const i18n={useI18n:()=>({t:(key:string,params:Record<string,string>={},fallback?:string)=>
 Object.entries(params).reduce((text,[name,value])=>text.replaceAll(`{{${name}}}`,value).replaceAll(`{${name}}`,value),(strings as Record<string,string>)[key]??fallback??key)})};
const panel=createPtzAttentionRequestOperatorPanel(api as any);
document.documentElement.dataset.toposyncTheme='topo-night';
installPtzAttentionStyles();
function Fixture(){
 const [config,setConfig]=useState<Record<string,unknown>>({profile_id:'fixed'});
 (window as any).__operatorConfig=config;
 return <main style={{maxWidth:680,margin:'24px auto',padding:16}}>
  <p>INTERFACE DE TESTE · DADOS SIMULADOS</p>
  {panel.render({config,i18n,showAdvanced:false,updateConfig:(patch:object)=>setConfig(value=>({...value,...patch}))} as any)}
 </main>;
}
createRoot(document.getElementById('root')!).render(<Fixture/>);
