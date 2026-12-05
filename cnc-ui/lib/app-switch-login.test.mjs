import test from 'node:test';
import assert from 'node:assert/strict';
import {loginDestination} from './login-destination.ts';
import {NextRequest} from 'next/server.js';
import ts from 'typescript';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import * as auth from './auth.ts';
const require=createRequire(import.meta.url), mod={exports:{}};
const compiled=ts.transpileModule(readFileSync(new URL('../proxy.ts',import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS}}).outputText;
new Function('require','exports',compiled)(name=>name==='./lib/auth'?auth:require(name),mod.exports);
const {proxy}=mod.exports;
test('expired app switch redirects to login and preserves destination',()=>{
 const r=proxy(new NextRequest('http://localhost:8120/api/apps/internet-map'));
 assert.equal(r.status,307);
 const u=new URL(r.headers.get('location'));assert.equal(u.pathname,'/login');
 assert.equal(loginDestination(u.searchParams.get('next')),'/api/apps/internet-map');
});
test('ordinary APIs still require authentication',()=>{
 assert.equal(proxy(new NextRequest('http://localhost:8120/api/workers')).status,401);
 assert.equal(proxy(new NextRequest('http://localhost:8120/api/apps/internet-map',{method:'POST'})).status,401);
});
test('login rejects external and unknown destinations',()=>{
 for(const v of ['//evil.example/','https://evil.example/','/api/apps/other','/\\evil.example/']) assert.equal(loginDestination(v),'/dashboard');
});

test('valid session can switch apps and invalid session must sign in',()=>{
 process.env.CNC_SESSION_SECRET='test-only-session-secret-at-least-32-characters';
 const token=auth.createSession();
 const good=proxy(new NextRequest('http://localhost/api/apps/internet-map',{headers:{cookie:`${auth.SESSION_COOKIE}=${token}`}}));
 assert.equal(good.headers.get('x-middleware-next'),'1');
 const bad=proxy(new NextRequest('http://localhost/api/apps/internet-map',{headers:{cookie:`${auth.SESSION_COOKIE}=invalid`}}));
 assert.equal(new URL(bad.headers.get('location')).pathname,'/login');
});
