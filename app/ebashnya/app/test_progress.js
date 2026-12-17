// Run from this directory with node test_progress.js
'use strict';
const fs = require('node:fs');
const assert = require('node:assert/strict');
const html = fs.readFileSync('public/index.html', 'utf8');
for (const script of html.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)) new Function(script[1]);
function between(text, start, end) {
  const offset = text.indexOf(start), stop = text.indexOf(end, offset + 1);
  assert(offset >= 0 && stop > offset, start);
  return text.slice(offset, stop);
}

const worker = fs.readFileSync('ac_worker.js', 'utf8');
const {L,check} = new Function('require', '__dirname',
  worker.slice(0, worker.indexOf('const rl =')) + '\nload();return {L,check};')(require, '.');
function issues(it) {
  return check({level:100, cls:'knight', maxCleared:600, room:601, st:{wins:600},
    inv:[it], eq:{armor:it.uid}}).issues.filter(i=>i.k==='stat');
}
const plate = L.makeItem(()=>0.99999,600,4,'ash_plate',1);
plate.stats.def = 4499;
assert.deepEqual(issues(plate), []);
plate.stats.def = 50000;
assert(issues(plate).some(i=>i.hard));
let tested=0;
for(const tpl of L.TEMPLATES) for(const ilvl of [1,100,600]) {
  const item=L.makeItem(()=>0.99999,ilvl,4,tpl.id,1);
  for(let i=0;i<L.UP_MAX;i++)L.upgradeItem(item);
  assert.deepEqual(issues(item),[],tpl.id+' level '+ilvl);
  tested++;
}
console.log('Checked '+tested+' upgraded items, reported armour and forged stats');

function makeButton(){
  let count=0,left=0,timer;
  const events={}, button={
    addEventListener:(type,fn)=>{events[type]=fn;}, contains:n=>n===button,
    click:()=>{events.click({});count++;}
  };
  const doc={hidden:false,addEventListener:()=>{},getElementById:()=>button,elementFromPoint:()=>button};
  new Function('document','$','setTimeout','cdLeft',
    'let fight=null,busy=false,fightGoPending=false,S={room:12};'+
    between(html,'let fightTouch=null','function fightRest('))(doc,()=>({hidden:true}),fn=>{timer=fn;},()=>left);
  const event={pointerId:1,isPrimary:true,pointerType:'touch',clientX:1,clientY:2};
  return {events,button,event,flush:()=>{if(timer)timer();},count:()=>count,rest:()=>{left=500;}};
}
for(const mode of ['normal','missing','cancel','drag','rest']){
  const b=makeButton();
  b.events.pointerdown(b.event);
  if(mode==='cancel')b.events.pointercancel();
  b.events.pointerup({...b.event,clientY:mode==='drag'?40:2});
  if(mode==='normal')b.button.click();
  if(mode==='rest')b.rest();
  b.flush();
  assert.equal(b.count(),['missing','normal'].includes(mode)?1:0,mode);
  if(mode==='missing'){
    let stopped=false;
    b.events.click({isTrusted:true,detail:1,preventDefault(){},stopImmediatePropagation(){stopped=true;}});
    assert(stopped);
  }
}
console.log('Checked normal, lost, delayed, cancelled, dragged and resting touches');

function cloud() {
  const db=new Map(),storage={setItem:(k,v)=>db.set(k,v),getItem:k=>db.get(k)};
  const net={tg:true,saveGet:async()=>({save:{level:4}})};
  const state=new Function('EmberNet','localStorage','sessionStorage','location',`
    const window={EmberNet},S={level:5,st:{wins:3,losses:0}},AUTO={on:false};
    const TG_UID=123,SAVE_KEY='user',SAVE_KEY_OLD='old',toast=()=>{};
    let storageOK;
    ${between(html,'let saveTimer=0;', 'setInterval(()=>{if(cloudDirty)')}
    ${between(html,'async function badSave(', '/* the owner wiped this hero')}
    return {persistNow,cloudFlush,badSave,dirty:()=>cloudDirty};
  `)(net,storage,storage,{reload(){}});
  return {db,net,state};
}
(async()=>{
  const {db,net,state}=cloud();
  let resolve;
  net.savePut=()=>new Promise(r=>{resolve=r;});
  const flushing=state.cloudFlush();
  state.persistNow();
  resolve({ok:1});
  assert(await flushing);
  assert(state.dirty());
  await state.badSave('test',false);
  assert.equal(JSON.parse(db.get('user')).level,4);
  assert.equal(db.get('user'),db.get('old'));
  const failed=cloud();
  failed.net.saveGet=async()=>null;
  failed.state.persistNow();
  await failed.state.badSave('test',false);
  assert.equal(JSON.parse(failed.db.get('user')).level,5);
  console.log('Checked pending changes, restoration of both copies and failed download');
})().catch(err=>{console.error(err);process.exitCode=1;});
