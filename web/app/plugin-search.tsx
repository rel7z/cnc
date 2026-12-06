'use client';
import {useCallback,useEffect,useState} from 'react';
import styles from './get.module.css';
type Choice={slug:string;name:string};
type Dataset={id:string;name:string;unique_domains:number;phase:string;processed:number;error?:string};
type Run={id:string;name:string;state:string;policy:{plugin_slugs:string[];snapshot_domains:number};completed?:number;detected?:number;not_detected?:number;inconclusive?:number;plugins?:{slug:string;name:string;domains:number}[]};
type Evidence={slug:string;asset_paths:string[];version_hints:string[]};
type Result={domain_id:number;host:string;state:string;matches:Evidence[];observed_at:string};
async function api<T>(path:string,body?:unknown,signal?:AbortSignal):Promise<T>{
 const r=await fetch('/api/v2/'+path,{method:body===undefined?'GET':'POST',headers:body===undefined?{}:{'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body),cache:'no-store',signal});
 const value=await r.json();if(!r.ok)throw Error(value.error||'Plugin search request failed');return value;
}
const fmt=(n?:number)=>Number(n||0).toLocaleString();
export default function PluginSearch({catalogVersion}:{catalogVersion?:string}){
 const [dataset,setDataset]=useState<Dataset|null>(null),[search,setSearch]=useState(''),[choices,setChoices]=useState<Choice[]>([]),[more,setMore]=useState(false);
 const [selected,setSelected]=useState<Record<string,string>>({}),[page,setPage]=useState(0),[busy,setBusy]=useState(false),[error,setError]=useState('');
 const [runs,setRuns]=useState<Run[]>([]),[runId,setRunId]=useState(''),[run,setRun]=useState<Run|null>(null);
 const [state,setState]=useState('detected'),[slug,setSlug]=useState(''),[after,setAfter]=useState(0),[history,setHistory]=useState<number[]>([]),[rows,setRows]=useState<Result[]>([]),[next,setNext]=useState<number|null>(null);
 const refresh=useCallback(async(signal?:AbortSignal)=>{
  const [d,r]=await Promise.all([api<Dataset>('plugins/dataset',undefined,signal),api<{items:Run[]}>('plugins/searches',undefined,signal)]);
  if(!signal?.aborted){setDataset(d);setRuns(r.items);}
 },[]);
 useEffect(()=>{const controller=new AbortController();const load=()=>void refresh(controller.signal).catch(e=>{if(!controller.signal.aborted)setError(e.message);});load();const timer=setInterval(load,5000);return()=>{controller.abort();clearInterval(timer);};},[refresh]);
 useEffect(()=>{const controller=new AbortController();const timer=setTimeout(()=>{
  void api<{items:Choice[];has_more:boolean}>('plugins/choices?'+new URLSearchParams({search}),undefined,controller.signal).then(r=>{if(!controller.signal.aborted){setChoices(r.items);setMore(r.has_more);setPage(0);}}).catch(e=>{if(!controller.signal.aborted)setError(e.message);});
 },250);return()=>{clearTimeout(timer);controller.abort();};},[search,catalogVersion]);
 useEffect(()=>{
  if(!runId){setRun(null);setRows([]);return;}
  const controller=new AbortController();const load=async()=>{
   try{
    const [r,result]=await Promise.all([api<Run>('plugins/searches/'+runId,undefined,controller.signal),api<{items:Result[];next:number|null}>('plugins/searches/'+runId+'/results?'+new URLSearchParams({state,slug,after:String(after)}),undefined,controller.signal)]);
    if(!controller.signal.aborted){setRun(r);setRows(result.items);setNext(result.next);}
   }catch(e){if(!controller.signal.aborted)setError(e instanceof Error?e.message:'Search results unavailable');}
  };
  void load();const timer=setInterval(()=>void load(),5000);return()=>{controller.abort();clearInterval(timer);};
 },[runId,state,slug,after]);
 function reset(){setAfter(0);setHistory([]);setRows([]);setNext(null);}
 function choose(p:Choice){setError('');setSelected(old=>{const n={...old};if(n[p.slug])delete n[p.slug];else if(Object.keys(n).length<1000)n[p.slug]=p.name;return n;});}
 function chooseAll(){const n={...selected};for(const p of choices){if(Object.keys(n).length>=1000)break;n[p.slug]=p.name;}setSelected(n);}
 async function start(){
  if(!dataset)return;setBusy(true);setError('');
  try{const r=await api<{id:string}>('runs',{name:'Plugin search '+new Date().toISOString(),datasets:[dataset.id],plugin_slugs:Object.keys(selected)});setRun(null);setRunId(r.id);setSlug('');setState('detected');reset();await refresh();}
  catch(e){setError(e instanceof Error?e.message:'Unable to start search');}finally{setBusy(false);}
 }
 const visible=choices.slice(page*50,(page+1)*50),count=Object.keys(selected).length;
 return <>
  <section className={styles.card}><span className={styles.caption}>DATASET → SELECT PLUGINS → SCAN</span><h2>Find WordPress plugins</h2>
   <p>Scan the deduplicated WordPress all-time dataset. A site matches when its homepage exposes evidence of any selected plugin.</p>
   <div className={styles.row}><span className={styles.badge}>{dataset?.name||'Loading WordPress all-time…'}</span><strong>{fmt(dataset?.unique_domains)} unique domains</strong><span className={styles.badge}>{dataset?.phase==='ready'?'Dataset ready':'Backfilling · '+fmt(dataset?.processed)+' records processed'}</span></div>
   {dataset?.error&&<p role='alert'>{dataset.error}</p>}{error&&<p role='alert'>{error}</p>}
   <div className={styles.row}><input aria-label='Find plugins to scan' placeholder='Search plugin name or slug' value={search} onChange={e=>{setSearch(e.target.value);setPage(0);}}/><button disabled={!choices.length} onClick={chooseAll}>Select matching plugins{more?' (first 1,000)':''}</button><button disabled={!count} onClick={()=>setSelected({})}>Clear selection</button></div>
   <p>{fmt(count)} / 1,000 selected · Selections stay when searching or changing pages.</p>
   {count>0&&<details><summary>Selected plugins ({fmt(count)})</summary><div className={styles.row} style={{maxHeight:240,overflowY:'auto'}}>{Object.entries(selected).map(([s,n])=><button key={s} aria-label={'Remove '+n} onClick={()=>choose({slug:s,name:n})}>{n} ×</button>)}</div></details>}
   <div className={styles.tableWrap}><table><thead><tr><th>Select</th><th>Plugin</th><th>Slug</th></tr></thead><tbody>{visible.map(p=><tr key={p.slug}><td><input type='checkbox' aria-label={'Select '+p.name} checked={Boolean(selected[p.slug])} disabled={count>=1000&&!selected[p.slug]} onChange={()=>choose(p)}/></td><td>{p.name}</td><td><code>{p.slug}</code></td></tr>)}{!visible.length&&<tr><td colSpan={3}>No matching plugins. Refresh the official catalog below if it is empty.</td></tr>}</tbody></table></div>
   <div className={styles.pagination}><button disabled={page===0} onClick={()=>setPage(p=>p-1)}>Previous plugins</button><span>Page {page+1} · {fmt(choices.length)} matches{more?' (limited to 1,000)':''}</span><button disabled={(page+1)*50>=choices.length} onClick={()=>setPage(p=>p+1)}>Next plugins</button></div>
   <button className={styles.primary} disabled={busy||!count||dataset?.phase!=='ready'||!dataset.unique_domains} onClick={()=>void start()}>{busy?'Starting…':`Start scan · ${fmt(dataset?.unique_domains)} domains · ${fmt(count)} plugins`}</button>
   <small>Fresh homepage GETs. The dataset is frozen for this run; newly discovered WordPress domains join the next scan. Up to 64 KiB and 32 observed plugins per homepage; incomplete coverage is inconclusive. Missing evidence does not prove absence.</small>
  </section>
  <section className={styles.card}><h2>Plugin search results</h2><select aria-label='Plugin search run' value={runId} onChange={e=>{setRunId(e.target.value);setRun(null);setSlug('');reset();}}><option value=''>Choose a plugin search</option>{runs.map(r=><option key={r.id} value={r.id}>{r.name} · {r.state}</option>)}</select>
   {run&&<><div className={styles.row}><span className={styles.badge}>{run.state}</span><strong>{fmt(run.completed)} / {fmt(run.policy.snapshot_domains)} completed</strong><span>{fmt(run.detected)} matched</span><span>{fmt(run.not_detected)} not detected</span><span>{fmt(run.inconclusive)} inconclusive</span></div><progress aria-label='Plugin search progress' max={Math.max(1,run.policy.snapshot_domains)} value={run.completed||0}/>
    <div className={styles.row}><select aria-label='Plugin search result status' value={state} onChange={e=>{setState(e.target.value);reset();}}><option value='detected'>Detected</option><option value='not_detected'>Not detected on complete homepage</option><option value='inconclusive'>Inconclusive</option></select><select aria-label='Plugin search result plugin' value={slug} onChange={e=>{setSlug(e.target.value);setState('detected');reset();}}><option value=''>Any selected plugin</option>{run.plugins?.map(p=><option key={p.slug} value={p.slug}>{p.name} · {fmt(p.domains)} domains</option>)}</select><a href={'/api/v2/plugins/searches/'+runId+'/download?'+new URLSearchParams({slug})}>Download matched domains · TXT</a></div>
    {run.state!=='completed'&&<small>Results update during the scan. Downloads contain matches available while exporting.</small>}
    <div className={styles.tableWrap}><table><thead><tr><th>Domain</th><th>Matched plugins / evidence</th><th>Observed</th></tr></thead><tbody>{rows.map(r=><tr key={r.domain_id}><td>{r.host}<small>{r.state}</small></td><td>{r.matches.length?r.matches.map(p=><div key={p.slug}><strong>{p.slug}</strong>{p.asset_paths.map(path=><small key={path}><code>{path}</code></small>)}<small>Asset version hints: {p.version_hints.join(', ')||'Unknown'}</small></div>):'No matching evidence'}</td><td>{new Date(r.observed_at).toLocaleString()}</td></tr>)}{!rows.length&&<tr><td colSpan={3}>No results in this view yet.</td></tr>}</tbody></table></div>
    <div className={styles.pagination}><button disabled={!history.length} onClick={()=>{const h=[...history];setAfter(h.pop()||0);setHistory(h);}}>Previous domains</button><button disabled={next===null} onClick={()=>{if(next!==null){setHistory(h=>[...h,after]);setAfter(next);}}}>Next domains</button></div>
   </>}
  </section>
 </>;
}
