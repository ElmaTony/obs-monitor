const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const filename = process.env.OBS_MOBILE_TEST_HTML || path.join(__dirname, 'mobile.html');
const html = fs.readFileSync(filename, 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const flush = () => new Promise(resolve => setImmediate(resolve));
const state = (revision = 1, paused = false, extra = {}) => ({instance_id:'test-server', revision, connected:true, stale:false,
  active:true, paused, bytes:1048576, data_age_ms:0, duration_text:'00:01:23', size_text:'1.00 MB',
  size_exact_text:'1,048,576 字节', state_text:paused?'已暂停':'录制中', threshold_bytes:2147483648,
  alert_enabled:true, sound_enabled:true, alerted:false, busy:false, message:'',
  allowed:{start:false,pause:!paused,resume:paused,stop:true}, ...extra});

function harness(storageBlocked = false, options = {}) {
  let clock = 0, wall = 100000, timerId = 0;
  const timers = new Map(), requests = [], errors = [], events = {}, documentEvents = {};
  function element() {
    const classes = new Set();
    return {textContent:'', checked:false, disabled:false, style:{}, dataset:{}, attributes:{}, listeners:{},
      classList:{add:k=>classes.add(k), remove:(...keys)=>keys.forEach(k=>classes.delete(k)),
        toggle:(k,on)=>on?classes.add(k):classes.delete(k), contains:k=>classes.has(k)},
      addEventListener(type,fn){this.listeners[type]=fn;}, setAttribute(k,v){this.attributes[k]=String(v);},
      lastElementChild:{textContent:''}};
  }
  const ids = Object.fromEntries([...html.matchAll(/id="([^"]+)"/g)].map(m=>[m[1],element()]));
  const buttons = ['start','pause','resume','stop'].map(action=>Object.assign(element(),{dataset:{action}}));
  const local = options.local || new Map(), session = options.session || new Map();
  const storage = store => ({getItem(k){if(storageBlocked) throw Error('storage blocked');return store.get(k)||null;},
    setItem(k,v){if(storageBlocked) throw Error('storage blocked');store.set(k,v);},
    removeItem(k){if(storageBlocked) throw Error('storage blocked');store.delete(k);}});
  function schedule(fn, ms, interval = 0) {const id=++timerId;timers.set(id,{fn,at:clock+ms,interval});return id;}
  const rootClasses = new Set();
  const rootStyle = {};
  const metaMap = {'meta[name="theme-color"]':{content:''}, 'meta[name="apple-mobile-web-app-status-bar-style"]':{content:''}};
  const document = {visibilityState:'visible', hidden:false,
    documentElement:{dataset:{}, style:rootStyle, classList:{add:k=>rootClasses.add(k), remove:k=>rootClasses.delete(k), contains:k=>rootClasses.has(k)}},
    getElementById:id=>ids[id], querySelector:selector=>metaMap[selector]||null, querySelectorAll:()=>buttons,
    addEventListener:(type,fn)=>{documentEvents[type]=fn;}};
  const location = {hash:options.hash ?? '#token=test-token', pathname:'/', origin:'http://pc:8765', href:'http://pc:8765/'};
  const context = vm.createContext({document, window:{addEventListener:(type,fn)=>{events[type]=fn;}},
    localStorage:storage(local), sessionStorage:storage(session), URLSearchParams, URL, AbortController,
    performance:{now:()=>clock}, Date:class extends Date {static now(){return wall;}}, location,
    history:{replaceState(_,__,value){location.hash=value.includes('#')?value.slice(value.indexOf('#')):'';}},
    setTimeout:(fn,ms)=>schedule(fn,ms),clearTimeout:id=>timers.delete(id),
    setInterval:(fn,ms)=>schedule(fn,ms,ms),clearInterval:id=>timers.delete(id),
    fetch:(url,options)=>new Promise((resolve,reject)=>requests.push({url,options,resolve,reject,done:false}))});
  try {vm.runInContext(script,context);} catch(error){errors.push(error);}
  async function advance(ms) {
    const end = clock+ms;
    for (let i=0;i<2000;i++) {
      const found=[...timers].filter(([,t])=>t.at<=end).sort((a,b)=>a[1].at-b[1].at)[0];
      if(!found) break;
      const [id,t]=found;wall+=t.at-clock;clock=t.at;timers.delete(id);
      if(t.interval) timers.set(id,{...t,at:clock+t.interval});
      try {const result=t.fn();if(result?.catch) result.catch(e=>errors.push(e));} catch(e){errors.push(e);}
      await flush();
    }
    wall+=end-clock;clock=end;await flush();
  }
  function pending(url) {return requests.find(r=>!r.done && !r.options.signal.aborted && r.url===url);}
  async function respond(request,value,status=200) {
    assert.ok(request,'Expected an outstanding request');request.done=true;
    request.resolve({ok:status>=200&&status<300,status,json:async()=>value});await flush();
  }
  async function initial() {await respond(pending('/api/status'),state());}
  return {ids,buttons,requests,errors,events,documentEvents,document,context,advance,pending,respond,initial,local,session,location,metaMap,
    button:action=>buttons.find(b=>b.dataset.action===action),setClock:value=>{clock=value;},setWallClock:value=>{wall=value;}};
}

async function oldBusyResponseAfterSuccess() {
  const h=harness();await h.initial();await h.advance(800);
  const oldPoll=h.pending('/api/status');assert.ok(oldPoll);
  const click=h.button('pause').listeners.click();
  await h.respond(h.pending('/api/control'),{ok:true,message:'暂停成功',state:state(3,true)});await click;
  await h.respond(oldPoll,state(2,false,{busy:true}));
  assert.equal(h.button('resume').disabled,false,'Old busy status must not disable a completed pause');
  assert.equal(h.button('stop').disabled,false);
}

async function oldNetworkFailureAfterSuccess() {
  const h=harness();await h.initial();await h.advance(800);
  const oldPoll=h.pending('/api/status');
  const click=h.button('pause').listeners.click();
  await h.respond(h.pending('/api/control'),{ok:true,message:'暂停成功',state:state(3,true)});await click;
  oldPoll.done=true;oldPoll.reject(Error('late network failure'));await flush();
  assert.equal(h.button('resume').disabled,false,'A superseded poll failure must not overwrite successful control');
}

async function soundToggleVersusPolling() {
  const h=harness();await h.initial();await h.advance(800);
  const oldPoll=h.pending('/api/status');
  h.ids.sound.checked=false;const change=h.ids.sound.listeners.change();
  await h.respond(oldPoll,state(2));
  assert.equal(h.ids.sound.checked,false,'Polling must not undo an in-flight sound toggle');
  assert.equal(h.ids.sound.disabled,true);
  await h.respond(h.pending('/api/sound'),{ok:true,state:state(3,false,{sound_enabled:false})});await change;
  assert.equal(h.ids.sound.disabled,false);
}

async function repeatedPauseResumeWithReorderedResponses() {
  const h=harness();await h.initial();let revision=1;
  for(let i=0;i<120;i++) {
    await h.advance(800);const oldPoll=h.pending('/api/status');
    const action=i%2===0?'pause':'resume';
    assert.equal(h.button(action).disabled,false,`Correct action enabled before step ${i}`);
    const click=h.button(action).listeners.click();
    await h.respond(h.pending('/api/control'),{ok:true,message:'成功',state:state(revision+2,action==='pause')});
    await click;
    if(oldPoll) await h.respond(oldPoll,state(revision+1,action!=='pause',{busy:true}));
    revision+=2;
    assert.equal(h.button(action==='pause'?'resume':'pause').disabled,false,`No grey lock at step ${i}`);
    assert.equal(h.button('stop').disabled,false);
  }
  assert.equal(h.requests.filter(r=>r.url==='/api/control').length,120,'No automatic retry or duplicate controls');
  assert.deepEqual(h.errors,[]);
}

async function blockedStorageStillLoadsAndControls() {
  const h=harness(true);assert.deepEqual(h.errors,[],'Private/storage-blocked browsers must still initialize');
  await h.initial();assert.equal(h.button('pause').disabled,false);
}

async function staleWhileBackgroundedAndPageResume() {
  const h=harness();await h.initial();
  h.setClock(10000);
  h.events.pageshow?.();h.documentEvents.visibilitychange?.();await flush();
  assert.equal(h.button('pause').disabled,true,'Expired page state must not remain actionable on return');
  const request=h.requests.filter(r=>!r.done&&r.url==='/api/status').at(-1);
  await h.respond(request,state(20,true));
  assert.equal(h.button('resume').disabled,false,'Returning to the page refreshes status and unlocks controls');
}

async function rejectedControlRefreshesStateWithoutRetry() {
  const h=harness();await h.initial();
  const click=h.button('pause').listeners.click();
  await h.respond(h.pending('/api/control'),{message:'OBS refused'},409);await click;
  await h.respond(h.pending('/api/status'),state(3));
  assert.equal(h.button('pause').disabled,false);
  assert.equal(h.requests.filter(r=>r.url==='/api/control').length,1);
}

async function unknownControlResultReconcilesWithoutReplay() {
  const h=harness();await h.initial();
  const click=h.button('pause').listeners.click();
  const command=h.pending('/api/control');command.done=true;
  command.reject(Object.assign(Error('timeout'),{name:'AbortError'}));await click;
  await h.respond(h.pending('/api/status'),state(5,true));
  assert.equal(h.button('resume').disabled,false);
  assert.equal(h.requests.filter(r=>r.url==='/api/control').length,1);
}

async function newerPollWinsOverLateControlResponse() {
  const h=harness();await h.initial();
  const click=h.button('pause').listeners.click();
  h.events.pageshow();await flush();
  await h.respond(h.pending('/api/status'),state(10,false));
  await h.respond(h.pending('/api/control'),{ok:true,message:'成功',state:state(9,true)});await click;
  assert.equal(h.button('pause').disabled,false);
  assert.equal(h.button('resume').disabled,true);
}

async function duplicateTapDoesNotSendDuplicateCommand() {
  const h=harness();await h.initial();
  const click=h.button('pause').listeners.click();
  await h.button('pause').listeners.click();
  assert.equal(h.requests.filter(r=>r.url==='/api/control').length,1);
  await h.respond(h.pending('/api/control'),{ok:true,message:'成功',state:state(3,true)});await click;
  assert.equal(h.button('resume').disabled,false);
}

async function failedSoundSaveRestoresServerState() {
  const h=harness();await h.initial();
  h.ids.sound.checked=false;const change=h.ids.sound.listeners.change();
  await h.respond(h.pending('/api/sound'),{message:'save failed'},500);await change;
  assert.equal(h.ids.sound.checked,true);
  assert.equal(h.ids.sound.disabled,false);
}

async function timedOutPollRecoversAndMatchesVisualAvailability() {
  const h=harness();await h.initial();await h.advance(5000);
  const request=h.requests.find(r=>!r.done && r.url==='/api/status');request.done=true;
  request.reject(Object.assign(Error('timeout'),{name:'AbortError'}));await flush();
  assert.equal(h.button('pause').disabled,true);
  assert.ok(h.ids.notice.textContent.includes('连接超时'));
  await h.advance(800);await h.respond(h.pending('/api/status'),state(20,true));
  for(const button of h.buttons) {
    assert.equal(button.dataset.available,String(!button.disabled));
    assert.equal(button.attributes['aria-disabled'],String(button.disabled));
  }
  assert.equal(h.button('resume').disabled,false);
}

async function slowControlUsesTheDesktopConfirmationBudget() {
  const h = harness();
  await h.respond(h.pending('/api/status'), state(1, false, {control_timeout_ms:22000}));
  const click = h.button('pause').listeners.click();
  const request = h.pending('/api/control');
  await h.advance(11000);
  assert.equal(request.options.signal.aborted, false, 'A valid long confirmation must not be aborted at 10 seconds');
  await h.respond(request, {ok:true,message:'Paused',state:state(5, true)}); await click;
  assert.equal(h.button('resume').disabled, false);
  assert.equal(h.requests.filter(r=>r.url==='/api/control').length, 1);
}

async function pendingControlKeepsRecordingMetricsLive() {
  const h=harness();await h.initial();
  const click=h.button('pause').listeners.click();
  const command=h.pending('/api/control');
  await h.respond(h.pending('/api/status'),state(2,false,{busy:true,bytes:2097152,size_text:'2.00 MB',size_exact_text:'2,097,152 字节'}));
  assert.equal(h.ids.size.textContent,'2.00 MB');
  assert.ok(h.buttons.every(b=>b.disabled),'Pending control still blocks duplicate actions');
  await h.respond(command,{ok:true,message:'Paused',state:state(3,true)});await click;
  assert.equal(h.button('resume').disabled,false);
}

async function controlTimeoutAdaptsToRefreshedConfirmationBudget() {
  const h=harness();
  await h.respond(h.pending('/api/status'),state(1,false,{control_timeout_ms:10000}));
  const click=h.button('pause').listeners.click();
  const command=h.pending('/api/control');
  await h.respond(h.pending('/api/status'),state(2,false,{busy:true,control_timeout_ms:40000}));
  await h.advance(800);
  const poll=h.pending('/api/status');poll.done=true;poll.reject(Error('temporary Wi-Fi loss'));await flush();
  await h.advance(15000);
  assert.equal(command.options.signal.aborted,false,'A refreshed frame-rate budget extends this in-flight request');
  await h.respond(command,{ok:true,message:'Paused',state:state(3,true)});await click;
  assert.equal(h.button('resume').disabled,false);
  assert.equal(h.requests.filter(r=>r.url==='/api/control').length,1);
}

async function initialNoSampleDoesNotAppendPreviousDataLabel() {
  const h=harness();
  await h.respond(h.pending('/api/status'),state(1,false,{connected:false,stale:true,active:false,bytes:0,data_age_ms:null,size_text:'—',size_exact_text:'尚未收到 OBS 数据',allowed:{start:false,pause:false,resume:false,stop:false}}));
  assert.equal(h.ids.exactSize.textContent,'尚未收到 OBS 数据');
  await h.advance(800);
  await h.respond(h.pending('/api/status'),state(2,false,{connected:false,stale:true,data_age_ms:5000}));
  assert.equal(h.ids.exactSize.textContent,'1,048,576 字节 · 上次有效数据');
}

async function nonJsonErrorResponseShowsFallbackMessage() {
  const h=harness();await h.initial();
  const click=h.button('pause').listeners.click();
  const command=h.pending('/api/control');command.done=true;
  command.resolve({ok:false,status:502,json:async()=>{throw new SyntaxError('Unexpected token');}});
  await click;
  assert.equal(h.ids.toast.textContent,'操作失败');
  assert.deepEqual(h.errors,[]);
}

async function disabledSizeAlertDoesNotTurnProgressBarRed() {
  const h=harness();
  await h.respond(h.pending('/api/status'),state(1,false,{alert_enabled:false,bytes:10*1073741824,threshold_bytes:1073741824}));
  assert.equal(h.ids.fill.style.width,'0%');
  assert.notEqual(h.ids.fill.style.background,'var(--red)');
}

async function networkFailureDuringControlAndSoundShowsLocalizedToast() {
  const h=harness();await h.initial();
  const click=h.button('pause').listeners.click();
  const command=h.pending('/api/control');command.done=true;
  command.reject(new TypeError('Failed to fetch'));await click;
  assert.ok(h.ids.toast.textContent.includes('无法连接电脑'));
  assert.ok(!h.ids.toast.textContent.includes('Failed to fetch'));
  h.ids.sound.checked=false;
  const change=h.ids.sound.listeners.change();
  const sound=h.pending('/api/sound');sound.done=true;
  sound.reject(new TypeError('Load failed'));await change;
  assert.ok(h.ids.toast.textContent.includes('无法连接电脑'));
  assert.ok(!h.ids.toast.textContent.includes('Load failed'));
}

async function stoppedRecordingUpdatesClockLabelAndThresholdFormatting() {
  const h=harness();
  await h.respond(h.pending('/api/status'),state(1,false,{active:false,bytes:500000,threshold_bytes:Math.floor(0.3*1073741824),allowed:{start:true,pause:false,resume:false,stop:false}}));
  assert.equal(h.ids.clockLabel.textContent,'上次录制时长');
  assert.equal(h.ids.limit.textContent,'提醒于 0.3 GB');
  await h.advance(800);
  await h.respond(h.pending('/api/status'),state(2,false,{active:true,bytes:1024,threshold_bytes:Math.floor(2.0*1073741824)}));
  assert.equal(h.ids.clockLabel.textContent,'录制时长');
}

async function getRequestsOmitContentTypeAndPostIncludesJson() {
  const h=harness();
  const statusReq=h.pending('/api/status');
  assert.equal(statusReq.options.headers['Content-Type'],undefined);
  await h.respond(statusReq,state());
  const click=h.button('pause').listeners.click();
  const ctrlReq=h.pending('/api/control');
  assert.equal(ctrlReq.options.headers['Content-Type'],'application/json');
  await h.respond(ctrlReq,{ok:true,message:'暂停成功',state:state(2,true)});await click;
}

async function clientValidationErrorPreservesMessageInToast() {
  const h=harness();await h.initial();
  const click=h.button('pause').listeners.click();
  const cmd=h.pending('/api/control');cmd.done=true;
  cmd.resolve({ok:true,status:200,json:async()=>{throw new SyntaxError('bad json');}});
  await click;
  assert.equal(h.ids.toast.textContent,'电脑返回的数据格式无效');
}

async function offlineBeforeFirstSampleDoesNotClaimPreviousData() {
  const h=harness();
  const req=h.pending('/api/status');req.done=true;
  req.reject(Error('offline'));await flush();
  assert.equal(h.ids.sizeHint.textContent,'等待重新连接电脑');
  assert.ok(!h.ids.sizeHint.textContent.includes('上次有效数据'));
}

async function pollFailureDuringPendingControlKeepsStateAndControlsPending() {
  const h=harness();await h.initial();
  const click=h.button('pause').listeners.click();
  const ctrl=h.pending('/api/control');
  const statusReq=h.pending('/api/status');
  statusReq.done=true;statusReq.reject(Object.assign(Error('timeout'),{name:'AbortError'}));await flush();
  assert.equal(h.ids.retry.hidden,true);
  assert.equal(h.ids.commandState.textContent,'正在确认暂停录制…');
  await h.respond(ctrl,{ok:true,message:'暂停录制成功',state:state(3,true)});await click;
  assert.equal(h.button('resume').disabled,false);
}

async function disabledAlertClearsAlertedHintAndPrefersThresholdGb() {
  const h=harness();
  await h.respond(h.pending('/api/status'),state(1,false,{alert_enabled:false,alerted:true,threshold_gb:0.5,threshold_bytes:Math.floor(0.5*1073741824)}));
  assert.equal(h.ids.limit.textContent,'大小提醒已关闭');
  assert.notEqual(h.ids.sizeHint.textContent,'本次录制已触发大小提醒');
  await h.advance(800);
  await h.respond(h.pending('/api/status'),state(2,false,{alert_enabled:true,alerted:false,threshold_gb:100000.5,threshold_bytes:Math.floor(100000.5*1073741824)}));
  assert.equal(h.ids.limit.textContent,'提醒于 100,000.5 GB');
}

async function manualRetryShowsPendingStateAndRecovers() {
  const h=harness();await h.initial();
  for(let i=0;i<4;i++) {
    await h.advance(i<2?800:800*2**(i-1));
    const req=h.pending('/api/status');req.done=true;req.reject(Error('offline'));await flush();
  }
  assert.equal(h.ids.retry.hidden,false);
  h.ids.retry.listeners.click();
  assert.equal(h.ids.retry.disabled,true);
  assert.equal(h.ids.retry.textContent,'正在重新连接…');
  h.ids.retry.listeners.click();
  assert.equal(h.requests.filter(r=>!r.done&&r.url==='/api/status').length,1);
  const req=h.pending('/api/status');req.done=true;req.reject(Error('still offline'));await flush();
  assert.equal(h.ids.retry.hidden,false);
  assert.equal(h.ids.retry.disabled,false);
  assert.equal(h.ids.retry.textContent,'重新连接电脑');
  h.ids.retry.listeners.click();
  await h.respond(h.pending('/api/status'),state(10));
  assert.equal(h.ids.retry.hidden,true);
  assert.equal(h.ids.retry.disabled,false);
}

async function soundToggleDisablesForgetAndRollsBackWhenConnectionDrops() {
  const h=harness();await h.initial();
  h.ids.sound.checked=false;
  const change=h.ids.sound.listeners.change();
  assert.equal(h.ids.forget.disabled,true);
  const soundReq=h.pending('/api/sound');
  await h.advance(800);
  const pollReq=h.pending('/api/status');pollReq.done=true;pollReq.reject(Error('offline'));await flush();
  soundReq.done=true;soundReq.reject(Error('offline'));await change;
  assert.equal(h.ids.sound.checked,true);
  assert.equal(h.ids.sound.disabled,true);
  assert.equal(h.ids.forget.disabled,true);
}

async function staleOrDisconnectedExceedingThresholdUsesMutedProgressBarAndInitialHint() {
  const h=harness();
  await h.respond(h.pending('/api/status'),state(1,false,{connected:false,stale:true,active:false,bytes:0,data_age_ms:null,size_text:'—',size_exact_text:'尚未收到 OBS 数据',allowed:{start:false,pause:false,resume:false,stop:false}}));
  assert.equal(h.ids.sizeHint.textContent,'等待连接 OBS');
  assert.equal(h.ids.fill.style.background,'var(--muted)');
  await h.advance(800);
  await h.respond(h.pending('/api/status'),state(2,false,{connected:true,stale:true,data_age_ms:5000,bytes:10*1073741824,threshold_bytes:1073741824}));
  assert.equal(h.ids.fill.style.background,'var(--muted)');
  assert.equal(h.ids.sizeHint.textContent,'数据已过期，等待重新连接 OBS');
}

async function nonObjectJsonResponseDoesNotThrowTypeError() {
  const h=harness();await h.initial();
  const click1=h.button('pause').listeners.click();
  const okNull=h.pending('/api/control');okNull.done=true;
  okNull.resolve({ok:true,status:200,json:async()=>null});await click1;
  assert.equal(h.ids.toast.textContent,'电脑返回的数据格式无效');
  const click2=h.button('pause').listeners.click();
  const errNull=h.pending('/api/control');errNull.done=true;
  errNull.resolve({ok:false,status:500,json:async()=>null});await click2;
  assert.equal(h.ids.toast.textContent,'操作失败');
  assert.deepEqual(h.errors,[]);
}

async function unknownControlResultLocksButtonsUntilStatusReconciles() {
  const h = harness();
  await h.initial();
  const click = h.button('pause').listeners.click();
  const command = h.pending('/api/control');
  command.done = true;
  command.reject(Object.assign(Error('timeout'), {name: 'AbortError'}));
  await click;
  assert.ok(h.buttons.every(b => b.disabled), 'Buttons must remain locked until status poll reconciles');
  assert.equal(h.ids.commandState.textContent, '正在确认操作结果…');
  await h.button('pause').listeners.click();
  assert.equal(h.requests.filter(r => r.url === '/api/control').length, 1);
  await h.respond(h.pending('/api/status'), state(5, true));
  assert.equal(h.button('resume').disabled, false);
  assert.equal(h.ids.commandState.textContent, '与电脑状态同步');
}

async function dirtyStoredOrUrlTokenIsSanitizedWithoutBreakingFetch() {
  const local = new Map([['obs-token', '脏数据\n无效']]);
  const h = harness(false, {local, hash: '#token=非法token值'});
  assert.equal(h.errors.length, 0);
  assert.equal(local.has('obs-token'), false);
  const req = h.pending('/api/status');
  assert.equal(req.options.headers['X-OBS-Token'], undefined);
  await h.respond(req, {message: '尚未配对'}, 401);
  assert.equal(h.ids.pairing.hidden, false);
}

async function offlineResetsProgressBarBackgroundToMuted() {
  const h = harness();
  await h.respond(h.pending('/api/status'), state(1, false, {bytes: 5 * 1073741824, threshold_bytes: 1073741824}));
  assert.equal(h.ids.fill.style.background, 'var(--red)');
  vm.runInContext('offline("连接已断开")', h.context);
  assert.equal(h.ids.fill.style.background, 'var(--muted)');
}

async function lateSoundResponseDoesNotUnlockReconcilingControlOrEnableForget() {
  const h = harness();
  await h.initial();
  h.ids.sound.checked = false;
  const soundChange = h.ids.sound.listeners.change();
  const soundReq = h.pending('/api/sound');
  const click = h.button('pause').listeners.click();
  const ctrlReq = h.pending('/api/control');
  ctrlReq.done = true;
  ctrlReq.reject(Object.assign(Error('timeout'), {name: 'AbortError'}));
  await click;
  assert.ok(h.buttons.every(b => b.disabled));
  assert.equal(h.ids.forget.disabled, true);
  await h.respond(soundReq, {ok: true, state: state(10, false, {sound_enabled: false})});
  await soundChange;
  assert.ok(h.buttons.every(b => b.disabled), 'Sound update must never unlock controls while reconciling');
  assert.equal(h.ids.forget.disabled, true);
  await h.respond(h.pending('/api/status'), state(11, true, {sound_enabled: false}));
  assert.equal(h.button('resume').disabled, false);
  assert.equal(h.ids.forget.disabled, false);
}

async function offlineEventTriggersImmediatePollAndHostExpiryDisablesSound() {
  const h = harness();
  await h.initial();
  assert.equal(h.ids.sound.disabled, false);
  await h.advance(800);
  const inFlight = h.pending('/api/status');
  assert.ok(inFlight);
  h.setWallClock(104000);
  await h.advance(500);
  assert.equal(h.ids.sound.disabled, true, 'Host expiry > 3s must disable sound toggle');
  await h.respond(inFlight, state(2, false, {connected: false, stale: true, active: false, bytes: 0, data_age_ms: null, allowed: {start: false, pause: false, resume: false, stop: false}}));
  assert.equal(h.ids.sound.disabled, false, 'Sound toggle remains available while desktop host responds');
  assert.ok(h.buttons.every(b => b.disabled));
  await h.advance(800);
  await h.respond(h.pending('/api/status'), state(3, false, {active: false, allowed: {start: true, pause: false, resume: false, stop: false}}));
  assert.equal(h.ids.hero.classList.contains('ready'), true);
  h.events.offline();
  assert.ok(h.pending('/api/status'));
}

async function pollLocalValidationErrorShowsExactMessageInsteadOfOfflineFallback() {
  const h = harness();
  const req = h.pending('/api/status');
  req.done = true;
  req.resolve({ok: true, status: 200, json: async () => ({bad: true})});
  await flush();
  assert.ok(h.ids.notice.textContent.includes('电脑返回的状态无效'));
}

async function pendingActionHighlightsClickedButtonAndSoundRollsBackWhenHostExpired() {
  const h = harness();
  await h.initial();
  const click = h.button('pause').listeners.click();
  assert.equal(h.button('pause').dataset.pending, 'true');
  assert.equal(h.button('stop').dataset.pending, 'false');
  assert.equal(h.ids.commandState.textContent, '正在确认暂停录制…');
  await h.respond(h.pending('/api/control'), {ok: true, message: '暂停成功', state: state(2, true)});
  await click;
  assert.equal(h.button('pause').dataset.pending, 'false');
  assert.equal(h.ids.commandState.textContent, '与电脑状态同步');
  // Host expires right as user toggles sound checkbox.
  h.setWallClock(105000);
  h.ids.sound.checked = false;
  await h.ids.sound.listeners.change();
  assert.equal(h.ids.sound.checked, true, 'Sound toggle must roll back visually when host is expired');
  assert.equal(h.requests.filter(r => r.url === '/api/sound').length, 0);
}

async function uncertainHttpStatusLocksControlsUntilStatusReconciles() {
  for (const statusCode of [408, 502, 503]) {
    const h = harness();
    await h.initial();
    const click = h.button('pause').listeners.click();
    await h.respond(h.pending('/api/control'), {message: 'temporary error'}, statusCode);
    await click;
    assert.ok(h.buttons.every(b => b.disabled), `HTTP ${statusCode} must lock controls until status reconciles`);
    assert.equal(h.ids.commandState.textContent, '正在确认操作结果…');
    await h.respond(h.pending('/api/status'), state(5, true));
    assert.equal(h.button('resume').disabled, false);
  }
}

async function ambientStateClassAndProgressGlowTrackRecordingState() {
  const h = harness();
  await h.respond(h.pending('/api/status'), state(1, false, {active: false, bytes: 0, allowed: {start: true, pause: false, resume: false, stop: false}}));
  assert.equal(h.ids.ambient.classList.contains('is-ready'), true);
  assert.equal(h.ids.ambient.classList.contains('is-live'), false);
  assert.equal(h.ids.fill.dataset.glow, 'false');
  assert.equal(h.ids.fill.style.color, 'transparent');
  await h.advance(800);
  await h.respond(h.pending('/api/status'), state(2, false, {active: true, bytes: 104857600}));
  assert.equal(h.ids.ambient.classList.contains('is-live'), true);
  assert.equal(h.ids.fill.dataset.glow, 'true');
  assert.equal(h.ids.fill.style.color, 'var(--red)');
  await h.advance(800);
  await h.respond(h.pending('/api/status'), state(3, true, {active: true, paused: true, bytes: 104857600}));
  assert.equal(h.ids.ambient.classList.contains('is-paused'), true);
  assert.equal(h.ids.fill.style.color, 'var(--warning)');
  await h.advance(800);
  await h.respond(h.pending('/api/status'), state(4, true, {alert_enabled: false, bytes: 104857600}));
  assert.equal(h.ids.fill.dataset.glow, 'false');
  assert.equal(h.ids.fill.style.color, 'transparent');
  vm.runInContext('offline("disconnected")', h.context);
  assert.equal(h.ids.ambient.classList.contains('is-paused'), false);
  assert.equal(h.ids.fill.dataset.glow, 'false');
}

async function mobileHtmlStaticContractsEliminateBlurAndPreserveSafety() {
  const scripts = [...html.matchAll(/<script>/g)];
  assert.equal(scripts.length, 1, 'mobile.html must preserve a single <script> tag');
  assert.ok(!/backdrop-filter\s*:/i.test(html), 'mobile.html must not use flickering backdrop-filter');
  assert.ok(!/feTurbulence/i.test(html), 'mobile.html must not render full-screen SVG turbulence grain');
  assert.ok(!/\.orb-(?:a|b|c|d)\b|@keyframes\s+drift/i.test(html), 'mobile.html must not animate drifting orb layers');
  assert.ok(!/\.logo::after/i.test(html), 'mobile.html must not wash out logo top with white overlay');
  assert.ok(!/\.orb[^{]*\{[^}]*filter:\s*blur\(/s.test(html), 'Orbs must not use expensive filter:blur');
  assert.ok(/\.pairing input\{[^}]*font-size:16px/s.test(html), 'Pairing input must use 16px to prevent iOS zoom');
  assert.ok(html.includes('rel="icon" type="image/svg+xml" href="data:image/svg+xml,'), 'Inline SVG favicon must exist');
  assert.ok(!/<(?:script|link|img)[^>]+(?:src|href)="https?:/i.test(html), 'No external CDN assets allowed');
}

async function hostExpiryDisablesForgetAndNoticeAvoidsRedundantWrites() {
  const h = harness();
  await h.initial();
  assert.equal(h.ids.forget.disabled, false);
  let noticeWrites = 0;
  let noticeValue = h.ids.notice.textContent;
  Object.defineProperty(h.ids.notice, 'textContent', {
    get: () => noticeValue,
    set: value => {noticeWrites++; noticeValue = value;},
  });
  await h.advance(800);
  await h.respond(h.pending('/api/status'), state(2, false, {connected: false, stale: true, active: false, data_age_ms: null, message: 'OBS 未连接', allowed: {start: false, pause: false, resume: false, stop: false}}));
  assert.equal(noticeWrites, 1);
  assert.equal(h.ids.forget.disabled, false, 'Forget stays enabled while desktop host responds');
  await h.advance(800);
  await h.respond(h.pending('/api/status'), state(3, false, {connected: false, stale: true, active: false, data_age_ms: null, message: 'OBS 未连接', allowed: {start: false, pause: false, resume: false, stop: false}}));
  assert.equal(noticeWrites, 1, 'Identical notice text must not be rewritten repeatedly');
  h.setWallClock(106000);
  await h.advance(500);
  assert.equal(h.ids.forget.disabled, true, 'Host expiry > 3s must disable forget button');
  await h.ids.forget.listeners.click();
  assert.equal(h.requests.filter(r => r.url === '/api/unpair').length, 0);
}

async function uncertainFlagAndRemotePendingActionSync() {
  const h = harness();
  await h.initial();
  const click = h.button('pause').listeners.click();
  await h.respond(h.pending('/api/control'), {ok: false, uncertain: true, message: '连接中断，操作结果未知'}, 409);
  await click;
  assert.ok(h.buttons.every(b => b.disabled), 'uncertain flag must lock controls until status reconciles');
  assert.equal(h.ids.commandState.textContent, '正在确认操作结果…');
  await h.respond(h.pending('/api/status'), state(2, false, {busy: true, pending_action: 'stop'}));
  assert.equal(h.button('stop').dataset.pending, 'true');
  assert.equal(h.button('pause').dataset.pending, 'false');
  assert.equal(h.ids.commandState.textContent, '电脑正在确认结束录制…');
  await h.advance(800);
  await h.respond(h.pending('/api/status'), state(3, false, {busy: false, pending_action: ''}));
  assert.equal(h.button('stop').dataset.pending, 'false');
  assert.equal(h.button('pause').disabled, false);
  assert.equal(h.ids.commandState.textContent, '与电脑状态同步');
}

async function updateViewAvoidsRedundantDomWritesOnIdenticalPoll() {
  const h = harness();
  await h.initial();
  const counts = {};
  for (const key of ['state', 'clock', 'size', 'commandState']) {
    let val = h.ids[key].textContent;
    counts[key] = 0;
    Object.defineProperty(h.ids[key], 'textContent', {
      get: () => val,
      set: next => {counts[key]++; val = next;},
    });
  }
  let pairVal = h.ids.pairLink.value || '';
  counts.pairLink = 0;
  Object.defineProperty(h.ids.pairLink, 'value', {
    get: () => pairVal,
    set: next => {counts.pairLink++; pairVal = next;},
  });
  await h.advance(800);
  await h.respond(h.pending('/api/status'), state(2));
  assert.deepEqual(counts, {state: 0, clock: 0, size: 0, commandState: 0, pairLink: 0});
}

async function connectingMessageUsesConnectingBadgeStateMatchingDesktop() {
  const h = harness();
  await h.respond(h.pending('/api/status'), state(1, false, {
    connected: false, stale: true, active: false, bytes: 0, data_age_ms: null,
    message: '正在重新连接 OBS…',
    allowed: {start: false, pause: false, resume: false, stop: false},
  }));
  assert.equal(h.ids.connection.dataset.state, 'connecting');
  assert.equal(h.ids.connection.lastElementChild.textContent, '正在连接');
  await h.advance(800);
  await h.respond(h.pending('/api/status'), state(2, false, {
    connected: false, stale: true, active: false, bytes: 0, data_age_ms: null,
    message: '未连接 OBS · 请打开 OBS 并检查 WebSocket 设置',
    allowed: {start: false, pause: false, resume: false, stop: false},
  }));
  assert.equal(h.ids.connection.dataset.state, 'offline');
  assert.equal(h.ids.connection.lastElementChild.textContent, 'OBS 未连接');
}

async function rejectedControl409AppliesReturnedStateImmediately() {
  const h = harness();
  await h.initial();
  assert.equal(h.button('pause').disabled, false);
  assert.equal(h.button('start').disabled, true);
  const click = h.button('pause').listeners.click();
  await h.respond(h.pending('/api/control'), {
    ok: false,
    message: '当前状态不能暂停录制',
    state: state(4, false, {
      active: false,
      paused: false,
      state_text: '准备就绪',
      allowed: {start: true, pause: false, resume: false, stop: false},
    }),
  }, 409);
  await click;
  // Before the follow-up status poll resolves, controls must already reflect the returned state.
  assert.equal(h.button('pause').disabled, true);
  assert.equal(h.button('stop').disabled, true);
  assert.equal(h.button('start').disabled, false);
  assert.equal(h.ids.state.textContent, '准备就绪');
}

async function autoRetrySyncsRetryButtonPendingStateAndResetsOnFailure() {
  const h = harness();
  await h.initial();
  for (let i = 0; i < 4; i++) {
    await h.advance(i < 2 ? 800 : 800 * 2 ** (i - 1));
    const req = h.pending('/api/status');
    req.done = true;
    req.reject(Error('offline'));
    await flush();
  }
  assert.equal(h.ids.retry.hidden, false);
  assert.equal(h.ids.retry.disabled, false);
  assert.equal(h.ids.retry.textContent, '重新连接电脑');
  // Network returns or page resumes -> poll starts automatically and disables #retry to prevent double-abort.
  h.events.online();
  assert.equal(h.ids.retry.disabled, true);
  assert.equal(h.ids.retry.textContent, '正在重新连接…');
  const req = h.pending('/api/status');
  req.done = true;
  req.reject(Error('still offline'));
  await flush();
  assert.equal(h.ids.retry.disabled, false);
  assert.equal(h.ids.retry.textContent, '重新连接电脑');
}

module.exports = {harness, state, flush};
if (require.main === module) (async()=>{
  let failed=0;
  for(const test of [oldBusyResponseAfterSuccess,oldNetworkFailureAfterSuccess,soundToggleVersusPolling,
    repeatedPauseResumeWithReorderedResponses,blockedStorageStillLoadsAndControls,staleWhileBackgroundedAndPageResume,
    rejectedControlRefreshesStateWithoutRetry,unknownControlResultReconcilesWithoutReplay,newerPollWinsOverLateControlResponse,
    duplicateTapDoesNotSendDuplicateCommand,failedSoundSaveRestoresServerState,timedOutPollRecoversAndMatchesVisualAvailability,
    slowControlUsesTheDesktopConfirmationBudget,pendingControlKeepsRecordingMetricsLive,
    controlTimeoutAdaptsToRefreshedConfirmationBudget,initialNoSampleDoesNotAppendPreviousDataLabel,
    nonJsonErrorResponseShowsFallbackMessage,disabledSizeAlertDoesNotTurnProgressBarRed,
    networkFailureDuringControlAndSoundShowsLocalizedToast,stoppedRecordingUpdatesClockLabelAndThresholdFormatting,
    getRequestsOmitContentTypeAndPostIncludesJson,clientValidationErrorPreservesMessageInToast,
    offlineBeforeFirstSampleDoesNotClaimPreviousData,pollFailureDuringPendingControlKeepsStateAndControlsPending,
    disabledAlertClearsAlertedHintAndPrefersThresholdGb,manualRetryShowsPendingStateAndRecovers,
    soundToggleDisablesForgetAndRollsBackWhenConnectionDrops,
    staleOrDisconnectedExceedingThresholdUsesMutedProgressBarAndInitialHint,nonObjectJsonResponseDoesNotThrowTypeError,
    unknownControlResultLocksButtonsUntilStatusReconciles,dirtyStoredOrUrlTokenIsSanitizedWithoutBreakingFetch,
    offlineResetsProgressBarBackgroundToMuted,lateSoundResponseDoesNotUnlockReconcilingControlOrEnableForget,
    offlineEventTriggersImmediatePollAndHostExpiryDisablesSound,pollLocalValidationErrorShowsExactMessageInsteadOfOfflineFallback,
    pendingActionHighlightsClickedButtonAndSoundRollsBackWhenHostExpired,
    uncertainHttpStatusLocksControlsUntilStatusReconciles,
    ambientStateClassAndProgressGlowTrackRecordingState,
    mobileHtmlStaticContractsEliminateBlurAndPreserveSafety,
    hostExpiryDisablesForgetAndNoticeAvoidsRedundantWrites,
    uncertainFlagAndRemotePendingActionSync,
    updateViewAvoidsRedundantDomWritesOnIdenticalPoll,
    connectingMessageUsesConnectingBadgeStateMatchingDesktop,
    rejectedControl409AppliesReturnedStateImmediately,
    autoRetrySyncsRetryButtonPendingStateAndResetsOnFailure]) {
    try {await test();console.log('PASS',test.name);} catch(error){failed++;console.error('FAIL',test.name,error.message);}
  }
  if(failed) process.exitCode=1;
})().catch(error=>{console.error(error);process.exitCode=1;});
