import {NextRequest} from 'next/server';
export const dynamic='force-dynamic';
export const runtime='nodejs';
async function proxy(request:NextRequest,context:{params:Promise<{path:string[]}>}){
 const {path}=await context.params;
 if(!path.length||path.some(p=>! /^[a-zA-Z0-9_-]+$/.test(p))||!['datasets','commoncrawl','runs','workers','results','metrics','benchmarks','artifacts','deployments','acquisitions','plugins'].includes(path[0]))return Response.json({error:'Unknown resource'},{status:404});
 const key=process.env.INTERNET_MAP_V2_KEY;
 if(!key)return Response.json({error:'Configure the GET control plane connection.'},{status:503});
 try{
  const base=new URL(process.env.INTERNET_MAP_V2_URL||'http://127.0.0.1:3510');
  if(base.username||base.password||base.protocol!=='https:'&&!(base.protocol==='http:'&&['127.0.0.1','localhost','[::1]'].includes(base.hostname)))throw Error('Invalid controller origin');
  const url=new URL('/api/v2/'+path.join('/'),base);url.search=request.nextUrl.search;
  const headers:Record<string,string>={Authorization:'Bearer '+key};
  const type=request.headers.get('content-type');if(type)headers['Content-Type']=type;
  const init:RequestInit&{duplex?:'half'}={method:request.method,headers,cache:'no-store',redirect:'error',signal:request.signal};
  if(request.method!=='GET'&&request.method!=='HEAD'){init.body=request.body;init.duplex='half';}
  const response=await fetch(url,init);
  const outgoing=new Headers({'Cache-Control':'no-store','Content-Type':response.headers.get('Content-Type')||'application/json'});
  const disposition=response.headers.get('Content-Disposition');if(disposition)outgoing.set('Content-Disposition',disposition);
  return new Response(response.body,{status:response.status,headers:outgoing});
 }catch{return Response.json({error:'GET controller is unavailable.'},{status:503});}
}
export {proxy as GET,proxy as POST};
