const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const script=fs.readFileSync('app/static/app.js','utf8');
const controls=[
  {type:'select-one',value:'50',dataset:{setting:'stream_fps'}},
  {type:'checkbox',checked:true,dataset:{setting:'fast_effects'}},
  {type:'checkbox',checked:true,dataset:{setting:'drum_isolation',on:'stems',off:'fast'}},
];
const context=vm.createContext({state:{settings:{stream_fps:20,fast_effects:false,drum_isolation:'fast'}},
  RADIOS:[],safe:fn=>fn,queueWrite:fn=>fn(),api:()=>{},
  document:{querySelectorAll:selector=>selector==='[data-setting]'?controls:[],querySelector:()=>null}});
vm.runInContext(script.slice(script.indexOf('function readSettings()'),script.indexOf('// ---- Show only')),context);
const read=()=>JSON.parse(JSON.stringify(vm.runInContext('readSettings()',context)));
assert.deepEqual(read(),{stream_fps:50,fast_effects:true,drum_isolation:'stems'});
vm.runInContext("writeSettings({stream_fps:25,fast_effects:false,drum_isolation:'fast'})",context);
assert.equal(controls[1].checked,false);
assert.equal(controls[2].checked,false);
assert.equal(Number(controls[0].value),25);
assert.deepEqual(read(),{stream_fps:25,fast_effects:false,drum_isolation:'fast'});
console.log('FPS settings preserve numeric, boolean and enum payloads.');
