import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import ts from 'typescript';

async function compiledFixture(source, imports, run) {
  const dir = await mkdtemp(join(tmpdir(), 'cnc-dashboard-wiring-'));
  try {
    let { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } });
    for (const [name, code] of Object.entries(imports)) {
      const file = join(dir, 'dependency-'+Object.keys(imports).indexOf(name)+'.mjs');
      await writeFile(file, code);
      outputText = outputText.replaceAll('"'+name+'"', JSON.stringify(pathToFileURL(file).href));
    }
    outputText = outputText.replaceAll('"@/lib/dashboard-stream"', JSON.stringify(new URL('./dashboard-stream.ts', import.meta.url).href));
    const entry = join(dir, 'entry.mjs');
    await writeFile(entry, outputText);
    return await run(await import(pathToFileURL(entry).href));
  } finally {
    await rm(dir, { recursive:true, force:true });
  }
}

test('actual events route projects snapshots, not just the standalone helper', async () => {
  const source = await readFile(new URL('../app/api/events/route.ts', import.meta.url), 'utf8');
  const originalFetch = globalThis.fetch;
  let cache;
  globalThis.fetch = async (_url, options) => {
    cache = options.cache;
    return new Response('event: snapshot\ndata: '+JSON.stringify({stats:{},jobs:[],workers:[{id:'w',enum_requests:{a:{active:2,queued:1,cancelled:0},b:{active:3,queued:4,cancelled:1}}}],tasks:[{result:{stdout:'x'.repeat(1024*1024)}}]})+'\n\n');
  };
  try {
    await compiledFixture(source, {}, async ({ GET }) => {
      const response = await GET(new Request('https://209.38.69.8/api/events'));
      const text = await response.text();
      const snapshot = JSON.parse(text.split('\ndata: ')[1]);
      assert.equal(cache,'no-store');
      assert.equal(response.headers.get('cache-control'),'no-cache, no-transform');
      assert.deepEqual(snapshot.tasks,[]);
      assert.deepEqual(snapshot.workers[0].enum_requests.total,{active:5,queued:5,cancelled:1});
      assert.ok(text.length<1000);
    });
  } finally { globalThis.fetch = originalFetch; }
});

test('actual server layout bootstraps live summaries without fetching historical task logs', async () => {
  const source = await readFile(new URL('../app/dashboard/layout.tsx', import.meta.url), 'utf8');
  const api = `
    export const calls=[];
    export async function fetchStats(){return {workers_online:1};}
    export async function fetchJobs(){return [{id:'j'}];}
    export async function fetchWorkers(){return [{id:'w',enum_requests:{a:{active:1,queued:2,cancelled:3}}}];}
    export async function fetchTasks(){throw Error('Historical task bootstrap is prohibited');}
    export function toRecord(rows){return Object.fromEntries(rows.map(x=>[x.id,x]));}
  `;
  const components = `export const EventProvider='EventProvider',TelegramWebAppInit='TelegramWebAppInit',Sidebar='Sidebar',ConnectionBanner='ConnectionBanner';`;
  await compiledFixture(source, {
    '@/lib/api': api,
    '@/components/providers/EventProvider': components,
    '@/components/providers/TelegramWebAppInit': components,
    '@/components/dashboard/Sidebar': components,
    '@/components/ui/ConnectionBanner': components,
    'react/jsx-runtime': 'export function jsx(type,props){return {type,props};} export const jsxs=jsx;',
  }, async ({ default: Layout }) => {
    const tree = await Layout({children:'fixture'});
    const data = tree.props.initialData;
    assert.equal(data.stats.workers_online,1);
    assert.equal(data.workers.w.id,'w');
    assert.deepEqual(data.workers.w.enum_requests.total,{active:1,queued:2,cancelled:3});
    assert.deepEqual(data.tasks,{});
  });
});
