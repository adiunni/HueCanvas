const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const script=fs.readFileSync('app/static/app.js','utf8');
const elements=new Map(),calls=[],storage=new Map();
function element(id){
  if(!elements.has(id))elements.set(id,{value:'',options:[],hidden:false,disabled:false,textContent:'',
    append(option){this.options.push(option);if(this.options.length===1)this.value=option.value;},
    replaceChildren(){this.options=[];this.value='';},setAttribute(){}});
  return elements.get(id);
}
let devices=[{id:1,name:'BlackHole 2ch',hostapi:0,channels:2,sample_rate:48000,loopback:true},
  {id:7,name:'USB master return',hostapi:0,channels:4,sample_rate:48000,loopback:false}];
element('audioFeed').value='dj';
const context=vm.createContext({$:element,state:{audio:{}},audioStarting:false,URLSearchParams,
  localStorage:{getItem:key=>storage.get(key),setItem:(key,value)=>storage.set(key,value)},
  document:{createElement:()=>({value:'',textContent:''})},
  safe:fn=>fn,refresh:async()=>{},notice:()=>{},updateAudioStatus:()=>{},
  api:async(path,method='GET',body)=>{
    calls.push({path,method,body});
    if(path==='/audio/devices')return {devices};
    if(path.startsWith('/audio/routing'))return {available:body?.mode!=='input'&&!path.includes('mode=input'),routed:null,candidates:[],message:'Check the master feed'};
    return {};
  }});
vm.runInContext(script.slice(script.indexOf('// Store device identity'),script.indexOf("$('music').onclick")),context);
const run=code=>vm.runInContext(code,context);
(async()=>{
  await run('loadAudioDevices()');assert.equal(element('audioDevice').value,'1');
  element('audioDevice').value='7';await element('audioDevice').onchange();
  assert.equal(element('audioFeed').value,'input');assert.equal(element('audioRoute').hidden,true);
  element('audioChannels').value='3,4';element('audioChannels').onchange();
  await run('loadAudioDevices()');
  assert.equal(element('audioDevice').value,'7');assert.equal(element('audioChannels').value,'3,4');
  devices=devices.map(device=>device.id===7?{...device,id:12}:device);
  await run('loadAudioDevices()');assert.equal(element('audioDevice').value,'12');
  assert.equal(element('audioChannels').value,'3,4');
  assert.equal(calls.filter(call=>call.method==='POST').length,0);
  await element('audioListen').onclick();
  const started=calls.find(call=>call.path==='/audio/start');
  assert.deepEqual(JSON.parse(JSON.stringify(started.body)),{device_id:12,channels:[3,4]});
  const stored=JSON.parse(storage.get('huecanvas.audio'));
  assert.equal(stored.device.name,'USB master return');assert.equal(stored.channels,'3,4');
  // A disconnected input's old numeric index can now belong to a microphone.
  devices=[devices[0],{id:12,name:'Microphone',hostapi:0,channels:1,sample_rate:48000,loopback:false}];
  await run('loadAudioDevices()');assert.equal(element('audioDevice').value,'');
  await assert.rejects(element('audioListen').onclick(),/Choose an audio input/);
  assert.equal(calls.filter(call=>call.path==='/audio/start').length,1);
  element('audioFeed').value='dj';await element('audioFeed').onchange();
  assert.equal(element('audioDevice').value,'1');assert.equal(element('audioChannels').value,'1,2');
  assert.equal(element('audioRoute').textContent,'Use BlackHole for the DJ copy');
  assert.equal(calls.filter(call=>call.method==='POST').length,1);
  console.log('Audio setup preserves device identity and master channels; capture requires Listen.');
})().catch(error=>{console.error(error);process.exitCode=1;});
