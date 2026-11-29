const {test}=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),vm=require("node:vm"),path=require("node:path");
const source=fs.readFileSync(path.join(__dirname,"../custom_components/lg_thinq_native_timer/frontend/lg-thinq-timer-card.js"),"utf8");
class El {
  constructor(tag=""){this.tagName=tag;this.children=[];this.style={};this.attrs={};this.events={};this.isConnected=false;this._text="";}
  attachShadow(){this.shadowRoot=new El("shadow");return this.shadowRoot;}
  append(...els){this.children.push(...els);}
  replaceChildren(...els){this.children=els;this._text="";}
  set textContent(v){this._text=String(v);this.children=[];}
  get textContent(){return this._text+this.children.map(c=>c.textContent).join("");}
  setAttribute(k,v){this.attrs[k]=v;}
  addEventListener(k,fn){this.events[k]=fn;}
  dispatchEvent(e){this.lastEvent=e;return true;}
}
function setup(){
  const registry=new Map(), intervals=new Map();let next=0;
  const context=vm.createContext({HTMLElement:El,
    document:{visibilityState:"visible",createElement:tag=>{
      const C=registry.get(tag);return C?new C():new El(tag);
    }},
    customElements:{get:k=>registry.get(k),define:(k,c)=>registry.set(k,c)},
    window:{},CustomEvent:class {constructor(type,data){this.type=type;Object.assign(this,data);}},
    setInterval:fn=>{intervals.set(++next,fn);return next;},
    clearInterval:id=>intervals.delete(id),Date,Number,console
  });
  vm.runInContext(source,context);
  return {Card:registry.get("lg-thinq-timer-card"),Editor:registry.get("lg-thinq-timer-card-editor"),context,intervals};
}
const entity="humidifier.test_lg";
const profile={
  relativeHourToStop:{type:"number",mode:["r","w"]},
  relativeMinuteToStop:{type:"number",mode:["r"]},
  relativeStopTimer:{type:"enum",mode:["r","w"],value:{r:["SET","UNSET"],w:["UNSET"]}}
};
function hass(handler){
  return {states:{[entity]:{state:"on",attributes:{friendly_name:"客廳除濕機"}}},
    callWS:handler|| (async()=>({response:{profile_sleepTimer:profile,observed:{timer_state:"UNSET",remaining_minutes:null}}})),
    callService:async()=>{}};
}
async function ready(env,handler){
  const card=new env.Card();card.setConfig({entity});card.hass=hass(handler);await card._read();return card;
}
test("card is registered once and empty config explains selection",()=>{
  const env=setup(),c=new env.Card();c.setConfig({});
  assert.equal(c._nodes.setup.hidden,false);
  vm.runInContext(source,env.context);
  assert.equal(env.context.window.customCards.length,1);
});
test("real ThinQ profile enables hours and leaves cancelled state explicit",async()=>{
  const c=await ready(setup());
  assert.equal(c._nodes.apply.disabled,false);
  assert.equal(c._nodes.cancel.disabled,true);
  assert.equal(c._nodes.time.textContent,"未設定");
});
test("inspect request has no minutes and set request converts dropdown hours",async()=>{
  const requests=[];const env=setup();
  const c=await ready(env,async req=>{
    requests.push(req);
    return {response:req.service==="inspect_timer"?
      {profile_sleepTimer:profile,observed:{timer_state:"UNSET"}}:
      {accepted_by_api:true,verified_by_readback:true,observed:{timer_state:"SET",remaining_minutes:120}}};
  });
  c._hours=2;await c._action("set_timer");
  assert.deepEqual(Object.keys(requests[0].service_data),["entity_id"]);
  assert.equal(requests[1].service_data.minutes,120);
  assert.equal(requests[1].return_response,true);
  assert.match(c._message,/已確認/);
});
test("cancel request never carries a stale minutes field",async()=>{
  const requests=[];const c=await ready(setup(),async req=>{
    requests.push(req);return {response:{profile_sleepTimer:profile,
      observed:{timer_state:"SET",remaining_minutes:58},verified_by_readback:true}};
  });
  await c._action("cancel_timer");
  assert.deepEqual(Object.keys(requests[1].service_data),["entity_id"]);
  assert.equal(requests[1].service,"cancel_timer");
});
test("API acceptance without verified state is not presented as success",async()=>{
  const c=await ready(setup());c._hass.callWS=async()=>({response:{accepted_by_api:true,verified_by_readback:false}});
  await c._action("set_timer");
  assert.match(c._message,/尚待 LG 確認/);assert.doesNotMatch(c._message,/已設定/);
});
test("rejected command is visible and controls recover",async()=>{
  const c=await ready(setup());c._hass.callWS=async()=>{throw new Error("LG error 2207");};
  await c._action("set_timer");
  assert.equal(c._error,true);assert.match(c._nodes.message.textContent,/2207/);
  assert.equal(c._busy,false);assert.equal(c._nodes.apply.disabled,false);
});
test("profile range limits dropdown and presets",async()=>{
  const c=await ready(setup());
  c._profile={relativeHourToStop:{mode:["w"],value:{w:{min:1,max:3,step:1}}}};
  c._syncControls();
  assert.deepEqual(Array.from(c._availableHours()),[1,2,3]);
  assert.equal(c._nodes.chips.find(x=>x.hours===8).button.disabled,true);
});
test("late previous-device response cannot overwrite selected device",async()=>{
  const env=setup();let resolve;
  const c=new env.Card();c.setConfig({entity});c.hass=hass(()=>new Promise(r=>resolve=r));
  const pending=c._read();c.setConfig({entity:"humidifier.other_lg"});
  resolve({response:{profile_sleepTimer:profile,observed:{timer_state:"SET",remaining_minutes:58}}});
  await pending;assert.equal(c._observed,null);assert.equal(c._validated,false);
});
test("off and unavailable disable timer apply; disconnect clears polling",async()=>{
  const env=setup(),c=await ready(env);
  for(const state of ["off","unavailable","unknown"]){
    c._hass.states[entity].state=state;c._update();assert.equal(c._nodes.apply.disabled,true);
  }
  c.connectedCallback();assert.equal(env.intervals.size,3);
  c.disconnectedCallback();assert.equal(env.intervals.size,0);
});
test("power uses selected entity and does not send a timer action",async()=>{
  const c=await ready(setup());const calls=[];
  c._hass.callService=async(...args)=>calls.push(args);
  await c._power();assert.equal(calls[0][0],"homeassistant");assert.equal(calls[0][1],"turn_off");
  assert.equal(calls[0][2].entity_id,entity);
});
test("title is text, configuration rejects non-power entities",()=>{
  const {Card}=setup(),c=new Card();
  c.setConfig({name:"<img src=x onerror=alert(1)>"});
  assert.equal(c._nodes.title.textContent,"<img src=x onerror=alert(1)>");
  assert.throws(()=>c.setConfig({entity:"sensor.humidity"}));
});
test("graphical editor preserves config when selecting an entity",()=>{
  const {Editor}=setup(),e=new Editor();e.setConfig({type:"custom:lg-thinq-timer-card",name:"客廳"});
  e._change("entity",entity);
  assert.equal(e.lastEvent.type,"config-changed");
  assert.equal(e.lastEvent.detail.config.entity,entity);
  assert.equal(e.lastEvent.detail.config.name,"客廳");
});

test("sections use content height instead of eight fixed rows",()=>{const {Card}=setup();const c=new Card(); assert.equal(c.getGridOptions().rows,"auto"); assert.equal(c.getGridOptions().min_rows,undefined);});
test("masonry reports measured card height",()=>{const {Card}=setup();const c=new Card();c.shadowRoot.querySelector=()=>({getBoundingClientRect:()=>({height:731})});assert.equal(c.getCardSize(),15);});

test("separate timer and power entities route to their own actions",async()=>{
 const requests=[],powerCalls=[];
 const c=await ready(setup(),async req=>{requests.push(req);return {response:{profile_sleepTimer:profile,observed:{timer_state:"SET",remaining_minutes:60},verified_by_readback:true}};});
 c.setConfig({entity,power_entity:"humidifier.test_lg_power"});
 c._hass.states["humidifier.test_lg_power"]={state:"on",attributes:{}};
 c._hass.callService=async(...args)=>powerCalls.push(args);
 await c._action("set_timer");await c._action("cancel_timer");await c._power();
 assert.equal(requests[1].service_data.entity_id,entity);
 assert.equal(requests[2].service_data.entity_id,entity);
 assert.equal(powerCalls[0][2].entity_id,"humidifier.test_lg_power");
});
test("power state comes from separate power entity",async()=>{
 const c=await ready(setup());c.setConfig({entity,power_entity:"switch.power"});
 c._hass.states["switch.power"]={state:"off",attributes:{}};c._update();
 assert.equal(c._nodes.apply.disabled,true);
 assert.equal(c._nodes.state.textContent,"已關機");
});

test("timer waits for confirmed response instead of showing old unset state",async()=>{
  const c=await ready(setup());let resolve;
  c._hass.callWS=()=>new Promise(r=>resolve=r);
  const action=c._action("set_timer");
  assert.equal(c._nodes.time.textContent,"等待確認");
  resolve({response:{verified_by_readback:true,observed:{timer_state:"SET",remaining_minutes:120}}});
  await action;
  assert.match(c._nodes.time.textContent,/2 小時/);
  assert.equal(c._pending,null);
});

test("unconfirmed response stays pending until fresh inspect updates the dial",async()=>{
  const c=await ready(setup());
  c._hass.callWS=async()=>({response:{verified_by_readback:false,observed:{timer_state:"UNSET"}}});
  await c._action("set_timer");
  assert.equal(c._nodes.time.textContent,"等待確認");
  c._hass.callWS=async()=>({response:{profile_sleepTimer:profile,observed:{timer_state:"SET",remaining_minutes:119}}});
  await c._read();
  assert.match(c._nodes.time.textContent,/1 小時 59 分/);
});

test("cancel also waits for confirmed state",async()=>{
  const c=await ready(setup());let resolve;
  c._hass.callWS=()=>new Promise(r=>resolve=r);
  const action=c._action("cancel_timer");
  assert.equal(c._nodes.time.textContent,"等待確認");
  resolve({response:{verified_by_readback:true,observed:{timer_state:"UNSET"}}});
  await action;
  assert.equal(c._nodes.time.textContent,"未設定");
});


test("stale UNSET during backend confirmation keeps dial pending",async()=>{
  const c=await ready(setup());
  c._hass.callWS=async()=>({response:{profile_sleepTimer:profile,
    observed:{timer_state:"UNSET"},confirmation:{status:"pending",operation:"set_timer"}}});
  await c._read();
  assert.equal(c._nodes.time.textContent,"等待確認");
  assert.equal(c._pending,"set_timer");
});
test("confirmation timeout is unknown instead of claiming timer is unset",async()=>{
  const c=await ready(setup());
  c._hass.callWS=async()=>({response:{profile_sleepTimer:profile,
    observed:{timer_state:"UNSET"},confirmation:{status:"unconfirmed",operation:"set_timer"}}});
  await c._read();
  assert.equal(c._nodes.time.textContent,"尚未確認");
  assert.equal(c._pending,null);
});
test("backend event refreshes an open card for externally submitted commands",async()=>{
  const c=await ready(setup());let callback,unsubscribed=false;
  c._hass.connection={subscribeEvents:async(fn,type)=>{
    assert.equal(type,"lg_thinq_native_timer_updated");callback=fn;
    return ()=>{unsubscribed=true;};
  }};
  c.isConnected=true;c.connectedCallback();await new Promise(setImmediate);
  let reads=0;
  c._hass.callWS=async()=>{reads++;return {response:{profile_sleepTimer:profile,
    observed:{timer_state:"SET",remaining_minutes:57},confirmation:{status:"confirmed"}}};};
  callback({data:{entity_id:"switch.same_device_power",status:"confirmed"}});
  await new Promise(setImmediate);
  assert.equal(reads,1);assert.match(c._nodes.time.textContent,/57 分/);
  c.disconnectedCallback();assert.equal(unsubscribed,true);
});
test("pending poll only reads status and never resends a command",async()=>{
  const env=setup(),c=await ready(env);c.connectedCallback();
  await new Promise(setImmediate);
  c._pending="set_timer";const services=[];
  c._hass.callWS=async req=>{services.push(req.service);return {response:{profile_sleepTimer:profile,
    observed:{timer_state:"SET",remaining_minutes:59},confirmation:{status:"confirmed"}}};};
  env.intervals.get(c._fastPoll)();
  await new Promise(setImmediate);
  assert.deepEqual(services,["inspect_timer"]);assert.equal(c._pending,null);
  c.disconnectedCallback();
});


async function liveCard() {
  const c=await ready(setup());let callback;
  c._hass.connection={subscribeEvents:async fn=>{callback=fn;return ()=>{};}};
  c.isConnected=true;c.connectedCallback();await new Promise(setImmediate);
  return {c,push:data=>callback({data})};
}
function timerPush(observed,extra={}) {
  return {source:"lg_push",entity_ids:[entity,"switch.same_device_power"],
    observed,observed_at:Date.now(),confirmation:{status:"idle"},...extra};
}
test("LG push updates dial directly without a status query",async()=>{
  const {c,push}=await liveCard();let reads=0;
  c._hass.callWS=async()=>{reads++;throw new Error("must not poll");};
  push(timerPush({timer_state:"SET",remaining_minutes:59}));
  assert.match(c._nodes.time.textContent,/59 分/);
  assert.match(c._nodes.stamp.textContent,/LG 即時推播/);
  assert.equal(reads,0);
  push(timerPush({timer_state:"UNSET",remaining_minutes:null}));
  assert.equal(c._nodes.time.textContent,"未設定");
  c.disconnectedCallback();
});
test("another LG device's push cannot alter the selected timer",async()=>{
  const {c,push}=await liveCard();
  push(timerPush({timer_state:"SET",remaining_minutes:59},{entity_ids:["humidifier.other"]}));
  assert.equal(c._nodes.time.textContent,"未設定");
  c.disconnectedCallback();
});
test("late stale inspect cannot overwrite push received while reading",async()=>{
  const {c,push}=await liveCard();let resolve;
  c._hass.callWS=()=>new Promise(r=>resolve=r);
  const read=c._read();
  push(timerPush({timer_state:"SET",remaining_minutes:59}));
  resolve({response:{profile_sleepTimer:profile,observed:{timer_state:"UNSET"}}});
  await read;
  assert.match(c._nodes.time.textContent,/59 分/);
  c.disconnectedCallback();
});
test("push received during set command wins over late control response",async()=>{
  const {c,push}=await liveCard();let resolve;
  c._hass.callWS=()=>new Promise(r=>resolve=r);
  const action=c._action("set_timer");
  push(timerPush({timer_state:"SET",remaining_minutes:120},{confirmation:{status:"confirmed"}}));
  assert.match(c._nodes.time.textContent,/2 小時/);
  resolve({response:{observed:{timer_state:"UNSET"},confirmation:{status:"pending",operation:"set_timer"}}});
  await action;
  assert.match(c._nodes.time.textContent,/2 小時/);
  assert.equal(c._pending,null);
  c.disconnectedCallback();
});
test("detached card ignores late push callback",async()=>{
  const {c,push}=await liveCard();
  c.disconnectedCallback();
  push(timerPush({timer_state:"SET",remaining_minutes:59}));
  assert.equal(c._nodes.time.textContent,"未設定");
});
test("card renders cached push age instead of restarting countdown on read",async()=>{
  const c=await ready(setup());
  c._hass.callWS=async()=>({response:{profile_sleepTimer:profile,source:"lg_push",
    observed_at:Date.now()-120000,observed:{timer_state:"SET",remaining_minutes:59}}});
  await c._read();
  assert.match(c._nodes.time.textContent,/57 分/);
});
