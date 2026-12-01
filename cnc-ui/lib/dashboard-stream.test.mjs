import test from 'node:test';
import assert from 'node:assert/strict';
import { dashboardEventStream, projectEventFrame, summarizeWorker } from './dashboard-stream.ts';

test('snapshot stays small with large historical logs and request maps', () => {
  const metrics = Object.fromEntries(Array.from({length:10000}, (_,i) => ['old'+i,{active:0,queued:0,cancelled:1}]));
  metrics.live = {active:3,queued:7,cancelled:0};
  const worker = {id:'w',enum_requests:metrics,resources:{network:{rx_bytes_per_second:123}}};
  const data = {workers:[worker],jobs:[{id:'j'}],stats:{workers_online:1},tasks:[{result:{stdout:'x'.repeat(4*1024*1024)}}]};
  const frame = projectEventFrame('event: snapshot\ndata: '+JSON.stringify(data));
  const result = JSON.parse(frame.split('\ndata: ')[1]);
  assert.ok(Buffer.byteLength(frame)<1000);
  assert.deepEqual(result.tasks,[]);
  assert.deepEqual(result.jobs,data.jobs);
  assert.deepEqual(result.workers[0].enum_requests.total,{active:3,queued:7,cancelled:10000});
  assert.equal(result.workers[0].resources.network.rx_bytes_per_second,123);
  assert.equal(data.tasks[0].result.stdout.length,4*1024*1024);
  assert.equal(Object.keys(worker.enum_requests).length,10001);
});

test('worker totals stay accurate and detailed task events are preserved', () => {
  assert.deepEqual(summarizeWorker({enum_requests:{a:{active:2,queued:3,cancelled:4},b:{active:5,queued:6,cancelled:7}}}).enum_requests.total,{active:7,queued:9,cancelled:11});
  const task='event: task_update\ndata: {"id":"t","result":{"stdout":"full result"}}';
  assert.equal(projectEventFrame(task),task);
  assert.equal(projectEventFrame('event: snapshot\ndata: invalid'),'event: snapshot\ndata: invalid');
});

test('stream handles split frame delimiters and UTF-8 without buffering a later event', async () => {
  const transform=dashboardEventStream();
  const reader=transform.readable.getReader();
  const writer=transform.writable.getWriter();
  const first='event: worker_update\r\ndata: '+JSON.stringify({id:'café',enum_requests:{one:{active:1,queued:2,cancelled:3}}})+'\r\n\r\n';
  const encoded=new TextEncoder().encode(first);
  const output=[];
  const reading=(async()=>{for(;;){const {value,done}=await reader.read();if(done)break;output.push(new TextDecoder().decode(value));}})();
  for(const byte of encoded) await writer.write(Uint8Array.of(byte));
  assert.equal(output.length,1,'first frame must be delivered without waiting for another event');
  assert.match(output[0],/café/);
  assert.deepEqual(JSON.parse(output[0].split('\ndata: ')[1]).enum_requests.total,{active:1,queued:2,cancelled:3});
  await writer.write(new TextEncoder().encode(': heartbeat\n\n'));
  await writer.close();await reading;
  assert.equal(output[1],': heartbeat\n\n');
});

test('large fragmented snapshots do not repeatedly scan accumulated logs', { timeout: 5000 }, async () => {
  const transform=dashboardEventStream();
  const reader=transform.readable.getReader();
  const writer=transform.writable.getWriter();
  const text='event: snapshot\ndata: '+JSON.stringify({workers:[],jobs:[],stats:{},tasks:[{result:{stdout:'x'.repeat(50*1024*1024)}}]})+'\n\n';
  const bytes=new TextEncoder().encode(text);
  const reading=(async()=>{let total=0;for(;;){const {value,done}=await reader.read();if(done)return total;total+=value.byteLength;}})();
  for(let i=0;i<bytes.length;i+=65536) await writer.write(bytes.subarray(i,i+65536));
  await writer.close();
  assert.ok(await reading<1000);
});
