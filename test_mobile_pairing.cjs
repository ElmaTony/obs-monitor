const assert = require('node:assert/strict');
const vm = require('node:vm');
const {harness, state, flush} = require('./test_mobile_races.cjs');
const savedToken = 'A'.repeat(43);

async function closeAndReopenBrowserAtRoot() {
  const local = new Map();
  const first = harness(false, {local, hash:'#token='+savedToken});
  await first.initial();
  assert.equal(local.get('obs-token'), savedToken);
  const second = harness(false, {local, session:new Map(), hash:''});
  const request = second.pending('/api/status');
  assert.equal(request.options.headers['X-OBS-Token'], savedToken);
  await second.respond(request, state());
  assert.equal(second.button('pause').disabled, false);
  assert.equal(second.ids.pairing.hidden, true);
}

async function cookieOnlyPairingWorksWithBlockedStorage() {
  const h = harness(true, {hash:''});
  const request = h.pending('/api/status');
  assert.equal(request.options.credentials, 'same-origin');
  assert.equal(request.options.headers['X-OBS-Token'], undefined);
  await h.respond(request, state());
  assert.equal(h.button('pause').disabled, false);
  assert.equal(h.ids.pairing.hidden, true);
}

async function legacySessionPairingMigratesToPersistentStorage() {
  const local = new Map(), session = new Map([['obs-token', savedToken]]);
  const h = harness(false, {local, session, hash:''});
  assert.equal(local.get('obs-token'), savedToken);
  await h.initial();
  assert.equal(h.button('pause').disabled, false);
}

async function originalFullLinkSurvivesBlockedStorage() {
  const h = harness(true, {hash:'#token='+savedToken});
  await h.initial();
  assert.equal(h.location.hash, '#token='+savedToken);
}

async function invalidPairingOffersLinkInsteadOfReloadLoop() {
  const h = harness(false, {hash:'#token='+savedToken});
  await h.respond(h.pending('/api/status'), {message:'请重新连接此设备'}, 401);
  assert.equal(h.ids.pairing.hidden, false);
  assert.equal(h.local.has('obs-token'), false);
  assert.equal(h.session.has('obs-token'), false);
  await h.advance(30000);
  assert.equal(h.requests.length, 1);
  h.ids.pairLink.value = 'http://pc:8765/#token='+savedToken;
  h.ids.pairConnect.listeners.click();
  assert.equal(h.ids.pairConnect.disabled, true);
  assert.equal(h.ids.pairConnect.textContent, '正在连接…');
  const request = h.pending('/api/status');
  assert.equal(request.options.headers['X-OBS-Token'], savedToken);
  await h.respond(request, state());
  assert.equal(h.ids.pairConnect.disabled, false);
  assert.equal(h.ids.pairConnect.textContent, '连接电脑');
  assert.equal(h.ids.pairLink.value, '');
  assert.equal(h.button('pause').disabled, false);
  assert.equal(h.ids.pairing.hidden, true);
}

async function foreignPairingLinkIsNotSentToCurrentComputer() {
  const h = harness(false, {hash:''});
  await h.respond(h.pending('/api/status'), {message:'尚未配对'}, 401);
  h.ids.pairLink.value = 'http://other-pc:8765/#token='+savedToken;
  h.ids.pairConnect.listeners.click();
  assert.equal(h.requests.length, 1);
  assert.ok(h.ids.notice.textContent.includes('不同'));
}

async function forgetClearsPairingOnlyAfterServerAcknowledges() {
  const h = harness(false, {hash:'#token='+savedToken});
  await h.initial();
  const forget = h.ids.forget.listeners.click();
  assert.equal(h.local.get('obs-token'), savedToken);
  await h.respond(h.pending('/api/unpair'), {ok:true});
  await forget;
  assert.equal(h.local.has('obs-token'), false);
  assert.equal(h.session.has('obs-token'), false);
  assert.equal(h.location.hash, '');
  assert.equal(h.ids.pairing.hidden, false);
  assert.ok(h.buttons.every(button=>button.disabled));
}

async function failedForgetKeepsExistingPairing() {
  const h = harness(false, {hash:'#token='+savedToken});
  await h.initial();
  const forget = h.ids.forget.listeners.click();
  await h.respond(h.pending('/api/unpair'), {message:'temporary failure'}, 500);
  await forget;
  assert.equal(h.local.get('obs-token'), savedToken);
  assert.equal(h.button('pause').disabled, false);
}

async function forgettingDeviceCannotRaceRecordingOrLatePolling() {
  const h = harness(); await h.initial(); await h.advance(800);
  const oldPoll = h.pending('/api/status');
  const forget = h.ids.forget.listeners.click();
  assert.ok(h.buttons.every(button=>button.disabled));
  assert.equal(h.ids.sound.disabled, true);
  await h.button('pause').listeners.click();
  assert.equal(h.requests.filter(request=>request.url==='/api/control').length, 0);
  await h.respond(h.pending('/api/unpair'), {ok:true}); await forget;
  await h.respond(oldPoll, state(30));
  assert.ok(h.buttons.every(button=>button.disabled));
  assert.equal(h.ids.pairing.hidden, false);
}

async function lostConnectionMarksRetainedSizeAsOldData() {
  const h = harness(); await h.initial(); await h.advance(800);
  const request = h.pending('/api/status'); request.done = true;
  request.reject(Error('offline')); await flush();
  assert.ok(h.ids.exactSize.textContent.endsWith(' · 上次有效数据'));
  assert.ok(h.ids.sizeHint.textContent.includes('上次有效数据'));
  assert.ok(h.buttons.every(button=>button.disabled));
}

async function restartedDesktopAcceptsLowerRevisionAndIgnoresOldInstance() {
  const h = harness();
  await h.respond(h.pending('/api/status'), state(100, true));
  vm.runInContext('render('+JSON.stringify(state(1, false, {instance_id:'new-server'}))+')', h.context);
  assert.equal(h.button('pause').disabled, false);
  vm.runInContext('render('+JSON.stringify(state(101, true))+')', h.context);
  assert.equal(h.button('pause').disabled, false);
  assert.equal(h.button('resume').disabled, true);
}

async function hiddenPageStopsPollingAndImmediatelyResumes() {
  const h = harness(); await h.initial();
  h.document.hidden = true;
  h.documentEvents.visibilitychange();
  const before = h.requests.length;
  await h.advance(60000);
  assert.equal(h.requests.length, before);
  h.document.hidden = false;
  h.documentEvents.visibilitychange();
  assert.equal(h.button('pause').disabled, true);
  await h.respond(h.pending('/api/status'), state(10, true));
  assert.equal(h.button('resume').disabled, false);
}

async function deviceSleepExpiresStateEvenWhenMonotonicClockStops() {
  const h = harness(); await h.initial();
  h.setWallClock(160000);
  h.events.pageshow();
  assert.equal(h.button('pause').disabled, true);
  await h.respond(h.pending('/api/status'), state(10));
  assert.equal(h.button('pause').disabled, false);
}

async function networkBackoffAndManualReconnectRecoverPairing() {
  const h = harness(); await h.initial();
  for (let i=0; i<4; i++) {
    await h.advance(i<2 ? 800 : 800 * 2 ** (i-1));
    const request = h.pending('/api/status');
    assert.ok(request); request.done = true; request.reject(Error('Wi-Fi disconnected')); await flush();
  }
  assert.equal(h.ids.pairing.hidden, true);
  assert.equal(h.ids.retry.hidden, false);
  const before = h.requests.length;
  await h.advance(800);
  assert.equal(h.requests.length, before);
  h.ids.retry.listeners.click();
  await h.respond(h.pending('/api/status'), state(30));
  assert.equal(h.button('pause').disabled, false);
}

async function oldUnauthorizedSoundResponseCannotEraseNewPairing() {
  const h = harness(false, {hash:'#token='+savedToken}); await h.initial();
  h.ids.sound.checked = false;
  const change = h.ids.sound.listeners.change();
  const oldSound = h.pending('/api/sound');
  await h.advance(800);
  await h.respond(h.pending('/api/status'), {message:'Pairing was reset'}, 401);
  const replacement = 'B'.repeat(43);
  h.ids.pairLink.value = 'http://pc:8765/#token='+replacement;
  h.ids.pairConnect.listeners.click();
  await h.respond(h.pending('/api/status'), state(20));
  await h.respond(oldSound, {message:'Old token is no longer valid'}, 401); await change;
  assert.equal(h.ids.pairing.hidden, true);
  assert.equal(h.local.get('obs-token'), replacement);
  assert.equal(h.button('pause').disabled, false);
}

async function oldControlResponseCannotUnpairAfterDesktopResetAndReconnection() {
  const h = harness(false, {hash:'#token='+savedToken}); await h.initial();
  const click = h.button('pause').listeners.click();
  const oldControl = h.pending('/api/control');
  h.events.pageshow();
  await h.respond(h.pending('/api/status'), {message:'Pairing was reset'}, 401);
  const replacement = 'C'.repeat(43);
  h.ids.pairLink.value = 'http://pc:8765/#token='+replacement;
  h.ids.pairConnect.listeners.click();
  await h.respond(h.pending('/api/status'), state(30, true));
  await h.respond(oldControl, {message:'Old token is no longer valid'}, 401); await click;
  assert.equal(h.ids.pairing.hidden, true);
  assert.equal(h.local.get('obs-token'), replacement);
  assert.equal(h.button('resume').disabled, false);
}

async function oldSuccessfulResponseCannotOverwriteStateAfterNewPairing() {
  const h = harness(false, {hash:'#token='+savedToken}); await h.initial();
  h.ids.sound.checked = false;
  const change = h.ids.sound.listeners.change();
  const oldSound = h.pending('/api/sound');
  await h.advance(800);
  await h.respond(h.pending('/api/status'), {message:'Pairing was reset'}, 401);
  h.ids.pairLink.value = 'http://pc:8765/#token='+'D'.repeat(43);
  h.ids.pairConnect.listeners.click();
  await h.respond(h.pending('/api/status'), state(20, false, {sound_enabled:true}));
  await h.respond(oldSound, {ok:true,state:state(999, true, {sound_enabled:false})}); await change;
  assert.equal(h.ids.sound.checked, true);
  assert.equal(h.button('pause').disabled, false);
}

async function reconnectionUnlocksControlsImmediatelyWhileOldControlStillInFlight() {
  const h = harness(false, {hash:'#token='+savedToken}); await h.initial();
  const oldClick = h.button('pause').listeners.click();
  const oldControl = h.pending('/api/control');
  h.events.pageshow();
  await h.respond(h.pending('/api/status'), {message:'Pairing was reset'}, 401);
  const replacement = 'E'.repeat(43);
  h.ids.pairLink.value = 'http://pc:8765/#token='+replacement;
  h.ids.pairConnect.listeners.click();
  await h.respond(h.pending('/api/status'), state(30, false));
  // Before the obsolete control request settles, the new pairing must already be usable.
  assert.equal(h.button('pause').disabled, false);
  const newClick = h.button('pause').listeners.click();
  const newControl = h.requests.filter(r=>!r.done && !r.options.signal.aborted && r.url==='/api/control').at(-1);
  assert.ok(newControl && newControl !== oldControl);
  // Late settlement of the old control must not clear the new control's pending lock.
  await h.respond(oldControl, {message:'Old token is no longer valid'}, 401); await oldClick;
  assert.ok(h.buttons.every(button=>button.disabled));
  await h.respond(newControl, {ok:true,message:'暂停成功',state:state(31, true)}); await newClick;
  assert.equal(h.button('resume').disabled, false);
}

async function forgetReceivingUnauthorizedTransitionsDirectlyToPairing() {
  const h = harness(false, {hash:'#token='+savedToken}); await h.initial();
  const forget = h.ids.forget.listeners.click();
  await h.respond(h.pending('/api/unpair'), {message:'配对已重置'}, 401); await forget;
  assert.equal(h.ids.pairing.hidden, false);
  assert.equal(h.local.has('obs-token'), false);
  assert.equal(h.ids.toast.textContent, '');
}

async function malformedPairingLinkShowsLocalizedError() {
  const h = harness(false, {hash:''});
  await h.respond(h.pending('/api/status'), {message:'尚未配对'}, 401);
  h.ids.pairLink.value = 'http://[invalid';
  h.ids.pairConnect.listeners.click();
  assert.ok(h.ids.notice.textContent.includes('复制链接'));
}

async function enterKeyInPairingInputSubmitsLink() {
  const h = harness(false, {hash:''});
  await h.respond(h.pending('/api/status'), {message:'尚未配对'}, 401);
  h.ids.pairLink.value = 'http://pc:8765/#token='+savedToken;
  h.ids.pairLink.listeners.keydown({key:'Enter'});
  const request = h.pending('/api/status');
  assert.equal(request.options.headers['X-OBS-Token'], savedToken);
  await h.respond(request, state());
  assert.equal(h.ids.pairing.hidden, true);
}

async function unauthorizedControlTransitionsToPairingWithoutDuplicateToast() {
  const h = harness(false, {hash:'#token='+savedToken}); await h.initial();
  const click = h.button('pause').listeners.click();
  await h.respond(h.pending('/api/control'), {message:'配对已重置'}, 401); await click;
  assert.equal(h.ids.pairing.hidden, false);
  assert.equal(h.ids.notice.textContent, '配对已重置');
  assert.equal(h.ids.toast.textContent, '');
}

async function schemelessForeignHostPortIsRejectedWithoutSendingToken() {
  const h = harness(false, {hash:''});
  await h.respond(h.pending('/api/status'), {message:'尚未配对'}, 401);
  h.ids.pairLink.value = '192.168.1.99:8765/#token='+savedToken;
  h.ids.pairConnect.listeners.click();
  assert.equal(h.requests.length, 1);
  assert.ok(h.ids.notice.textContent.includes('不同'));
}

async function failedPairingConnectDoesNotShowDuplicateRetryButton() {
  const h = harness(false, {hash:''});
  await h.respond(h.pending('/api/status'), {message:'尚未配对'}, 401);
  h.ids.pairLink.value = 'http://pc:8765/#token='+savedToken;
  h.ids.pairConnect.listeners.click();
  const req = h.pending('/api/status'); req.done = true;
  req.reject(Object.assign(Error('timeout'), {name:'AbortError'})); await flush();
  assert.equal(h.ids.pairing.hidden, false);
  assert.equal(h.ids.retry.hidden, true);
}

async function restrictedWebviewHistoryFailureDoesNotBreakPairing() {
  const h = harness(false, {hash:'#token='+savedToken});
  h.context.history.replaceState = () => {throw Error('SecurityError');};
  await h.respond(h.pending('/api/status'), {message:'需要配对'}, 401);
  assert.equal(h.ids.pairing.hidden, false);
  h.ids.pairLink.value = 'http://pc:8765/#token='+savedToken;
  h.ids.pairConnect.listeners.click();
  await h.respond(h.pending('/api/status'), state());
  assert.equal(h.ids.pairing.hidden, true);
  assert.equal(h.button('pause').disabled, false);
}

async function schemelessIpv6ForeignLinkIsRejectedWithoutSendingToken() {
  const h = harness(false, {hash:''});
  await h.respond(h.pending('/api/status'), {message:'尚未配对'}, 401);
  h.ids.pairLink.value = '[fd00::1]:8765/#token='+savedToken;
  h.ids.pairConnect.listeners.click();
  assert.equal(h.requests.length, 1);
  assert.ok(h.ids.notice.textContent.includes('不同'));
}

async function pairingRequiredUpdatesHintAndCommandState() {
  const h = harness(false, {hash:'#token='+savedToken});
  await h.initial();
  const forget = h.ids.forget.listeners.click();
  await h.respond(h.pending('/api/unpair'), {ok:true});
  await forget;
  assert.equal(h.ids.pairing.hidden, false);
  assert.equal(h.ids.retry.hidden, true);
  assert.equal(h.ids.sizeHint.textContent, '请先配对电脑');
  assert.equal(h.ids.commandState.textContent, '尚未配对');
}

async function zeroWidthCharactersInPastedPairingLinkAreCleaned() {
  const h = harness(false, {hash: ''});
  await h.respond(h.pending('/api/status'), {message: '尚未配对'}, 401);
  h.ids.pairLink.value = `\u200Bhttp://pc:8765/#token=${savedToken}\uFEFF`;
  h.ids.pairConnect.listeners.click();
  const request = h.pending('/api/status');
  assert.equal(request.options.headers['X-OBS-Token'], savedToken);
  await h.respond(request, state());
  assert.equal(h.ids.pairing.hidden, true);
}

async function requirePairingClearsPreviousSessionDashboardData() {
  const h = harness(false, {hash: '#token=' + savedToken});
  await h.initial();
  assert.equal(h.ids.clock.textContent, '00:01:23');
  assert.equal(h.ids.size.textContent, '1.00 MB');
  assert.equal(h.ids.sound.checked, true);
  await h.advance(800);
  await h.respond(h.pending('/api/status'), {message: '配对已重置'}, 401);
  assert.equal(h.ids.pairing.hidden, false);
  assert.equal(h.ids.clock.textContent, '00:00:00');
  assert.equal(h.ids.clockLabel.textContent, '录制时长');
  assert.equal(h.ids.size.textContent, '—');
  assert.equal(h.ids.exactSize.textContent, '尚未收到 OBS 数据');
  assert.equal(h.ids.limit.textContent, '');
  assert.equal(h.ids.fill.style.width, '0%');
  assert.equal(h.ids.sound.checked, false);
}

async function dirtyUrlHashTokenIsClearedOnBootAndSchemelessPathLinkWorks() {
  const h = harness(false, {hash: '#token=非法!'});
  assert.equal(h.location.hash, '');
  await h.respond(h.pending('/api/status'), {message: '尚未配对'}, 401);
  h.ids.pairLink.value = `\u00A0pc:8765/#token=${savedToken}\u2060`;
  h.ids.pairConnect.listeners.click();
  const req = h.pending('/api/status');
  assert.equal(req.options.headers['X-OBS-Token'], savedToken);
  await h.respond(req, state());
  assert.equal(h.ids.pairing.hidden, true);
}

async function hashchangeWithNewTokenReconnectsAutomatically() {
  const h = harness(false, {hash: ''});
  await h.respond(h.pending('/api/status'), {message: '配对已重置'}, 401);
  assert.equal(h.ids.pairing.hidden, false);
  h.location.hash = '#token=非法!';
  h.events.hashchange();
  assert.equal(h.location.hash, '');
  const replacement = 'F'.repeat(43);
  h.location.hash = '#token=' + replacement;
  h.events.hashchange();
  const req = h.pending('/api/status');
  assert.ok(req);
  assert.equal(req.options.headers['X-OBS-Token'], replacement);
  await h.respond(req, state(2));
  assert.equal(h.ids.pairing.hidden, true);
  assert.equal(h.local.get('obs-token'), replacement);
  assert.equal(h.button('pause').disabled, false);
}

async function imeComposingEnterDoesNotSubmitPairingLink() {
  const h = harness(false, {hash: ''});
  await h.respond(h.pending('/api/status'), {message: '尚未配对'}, 401);
  h.ids.pairLink.value = 'http://pc:8765/#token=' + savedToken;
  const before = h.requests.length;
  h.ids.pairLink.listeners.keydown({key: 'Enter', isComposing: true});
  assert.equal(h.requests.length, before);
}

async function forgetShowsPendingTextAndSurfacesServerError() {
  const h = harness(false, {hash: '#token=' + savedToken});
  await h.initial();
  const forget = h.ids.forget.listeners.click();
  assert.equal(h.ids.forget.textContent, '正在解除…');
  await h.respond(h.pending('/api/unpair'), {message: '电脑正在重启服务'}, 503);
  await forget;
  assert.equal(h.ids.forget.textContent, '忘记此设备');
  assert.equal(h.ids.toast.textContent, '电脑正在重启服务');
}

async function editingPairingLinkClearsLocalValidationNoticeButKeepsResetNotice() {
  const h = harness(false, {hash: ''});
  await h.respond(h.pending('/api/status'), {message: '配对已重置，请重新扫码'}, 401);
  assert.equal(h.ids.notice.textContent, '配对已重置，请重新扫码');
  h.ids.pairLink.listeners.input();
  assert.equal(h.ids.notice.textContent, '配对已重置，请重新扫码', 'Security notice must not be cleared by typing');
  h.ids.pairLink.value = 'not-a-valid-link';
  h.ids.pairConnect.listeners.click();
  assert.ok(h.ids.notice.textContent.includes('复制链接'));
  h.ids.pairLink.listeners.input();
  assert.equal(h.ids.notice.textContent, '');
}

async function hashchangeDisablesConnectButtonAndValidationMarksAriaInvalid() {
  const h = harness(false, {hash: ''});
  await h.respond(h.pending('/api/status'), {message: '尚未配对'}, 401);
  h.ids.pairLink.value = 'not-a-valid-link';
  h.ids.pairConnect.listeners.click();
  assert.equal(h.ids.pairLink.attributes['aria-invalid'], 'true');
  h.ids.pairLink.listeners.input();
  assert.equal(h.ids.pairLink.attributes['aria-invalid'], 'false');
  h.ids.pairLink.value = 'not-a-valid-link';
  h.ids.pairConnect.listeners.click();
  assert.equal(h.ids.pairLink.attributes['aria-invalid'], 'true');
  const replacement = 'G'.repeat(43);
  h.location.hash = '#token=' + replacement;
  h.events.hashchange();
  assert.equal(h.ids.pairConnect.disabled, true);
  assert.equal(h.ids.pairConnect.textContent, '正在连接…');
  assert.equal(h.ids.pairLink.attributes['aria-invalid'], 'false');
  await h.respond(h.pending('/api/status'), state(2));
  assert.equal(h.ids.pairing.hidden, true);
  assert.equal(h.ids.pairConnect.disabled, false);
}

async function themeToggleUpdatesAriaStateAndFullwidthSpaceInLinkIsCleaned() {
  const h = harness(false, {hash: ''});
  assert.equal(h.ids.theme.attributes['aria-pressed'], 'false');
  assert.equal(h.document.documentElement.classList.contains('theme-switching'), false);
  assert.equal(h.document.documentElement.style.colorScheme, 'light');
  h.ids.theme.listeners.click();
  assert.equal(h.document.documentElement.dataset.theme, 'dark');
  assert.equal(h.document.documentElement.classList.contains('theme-switching'), true);
  assert.equal(h.metaMap['meta[name="theme-color"]'].content, '#0c0d10');
  assert.equal(h.metaMap['meta[name="apple-mobile-web-app-status-bar-style"]'].content, 'black-translucent');
  assert.equal(h.document.documentElement.style.colorScheme, 'dark', 'colorScheme syncs immediately to prevent post-transition flash');
  await h.advance(250);
  assert.equal(h.document.documentElement.classList.contains('theme-switching'), false);
  assert.equal(h.document.documentElement.style.colorScheme, 'dark');
  assert.equal(h.ids.theme.attributes['aria-pressed'], 'true');
  assert.equal(h.ids.theme.attributes['aria-label'], '切换到浅色主题');
  await h.respond(h.pending('/api/status'), {message: '尚未配对'}, 401);
  h.ids.pairLink.value = `\u3000http://pc:8765/#token=${savedToken}\u3000`;
  h.ids.pairConnect.listeners.click();
  const req = h.pending('/api/status');
  assert.equal(req.options.headers['X-OBS-Token'], savedToken);
  await h.respond(req, state(1));
  assert.equal(h.ids.pairing.hidden, true);
}

async function stuckRetryButtonResetsWhenBackgrounded() {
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
  h.ids.retry.listeners.click();
  assert.equal(h.ids.retry.disabled, true);
  assert.equal(h.ids.retry.textContent, '正在重新连接…');
  h.document.hidden = true;
  h.documentEvents.visibilitychange();
  assert.equal(h.ids.retry.disabled, false);
  assert.equal(h.ids.retry.textContent, '重新连接电脑');
}

async function stuckPairConnectButtonResetsWhenBackgrounded() {
  const h = harness(false, {hash: ''});
  await h.respond(h.pending('/api/status'), {message: '尚未配对'}, 401);
  assert.equal(h.ids.pairing.hidden, false);
  h.ids.pairLink.value = 'http://pc:8765/#token=' + savedToken;
  h.ids.pairConnect.listeners.click();
  assert.equal(h.ids.pairConnect.disabled, true);
  assert.equal(h.ids.pairConnect.textContent, '正在连接…');
  h.document.hidden = true;
  h.documentEvents.visibilitychange();
  assert.equal(h.ids.pairConnect.disabled, false);
  assert.equal(h.ids.pairConnect.textContent, '连接电脑');
  h.location.hash = '#token=' + 'H'.repeat(43);
  h.events.hashchange();
  assert.equal(h.ids.pairConnect.disabled, false, 'Background hashchange must not disable pairConnect');
}

async function forgettingDeviceBlocksResumeAndOfflinePolling() {
  const h = harness(false, {hash: '#token=' + savedToken});
  await h.initial();
  const forget = h.ids.forget.listeners.click();
  const unpairReq = h.pending('/api/unpair');
  const before = h.requests.length;
  h.document.hidden = false;
  h.documentEvents.visibilitychange();
  h.events.pageshow();
  h.events.online();
  h.events.offline();
  await flush();
  assert.equal(h.requests.length, before, 'No status poll may start while unpairing is in flight');
  await h.respond(unpairReq, {ok: true});
  await forget;
  assert.equal(h.ids.pairing.hidden, false);
}

async function hashchangeClearsPendingUiAndDisablesRetryWhenOffline() {
  const h = harness(false, {hash: '#token=' + savedToken});
  await h.initial();
  const forget = h.ids.forget.listeners.click();
  const unpairReq = h.pending('/api/unpair');
  assert.equal(h.ids.forget.textContent, '正在解除…');
  const nextToken = 'J'.repeat(43);
  h.location.hash = '#token=' + nextToken;
  h.events.hashchange();
  assert.equal(h.ids.forget.textContent, '忘记此设备');
  assert.equal(h.ids.pairConnect.disabled, false);
  await h.respond(h.pending('/api/status'), state(10));
  unpairReq.done = true;
  unpairReq.reject(Object.assign(Error('aborted'), {name: 'AbortError'}));
  await forget;
  assert.equal(h.ids.pairing.hidden, true);
  assert.equal(h.button('pause').disabled, false);

  for (let i = 0; i < 4; i++) {
    await h.advance(i < 2 ? 800 : 800 * 2 ** (i - 1));
    const req = h.pending('/api/status');
    req.done = true;
    req.reject(Error('offline'));
    await flush();
  }
  assert.equal(h.ids.retry.hidden, false);
  assert.equal(h.ids.retry.disabled, false);
  h.location.hash = '#token=' + nextToken;
  h.events.hashchange();
  assert.equal(h.ids.retry.disabled, true);
  assert.equal(h.ids.retry.textContent, '正在重新连接…');
  await h.respond(h.pending('/api/status'), state(12));
  assert.equal(h.ids.retry.hidden, true);
  assert.equal(h.ids.retry.disabled, false);
}

async function invalidLinkDuringPairingBackoffStopsOldPollingAndKeyCode229Ignored() {
  const h = harness(false, {hash: ''});
  await h.respond(h.pending('/api/status'), {message: '尚未配对'}, 401);
  h.ids.pairLink.value = 'http://pc:8765/#token=' + savedToken;
  h.ids.pairConnect.listeners.click();
  const firstAttempt = h.pending('/api/status');
  firstAttempt.done = true;
  firstAttempt.reject(Error('offline'));
  await flush();
  assert.equal(h.ids.pairing.hidden, false);
  const requestsBeforeInvalid = h.requests.length;
  h.ids.pairLink.value = 'invalid-link';
  h.ids.pairLink.listeners.keydown({key: 'Enter', isComposing: false, keyCode: 229});
  assert.equal(h.requests.length, requestsBeforeInvalid);
  assert.notEqual(h.ids.pairLink.attributes['aria-invalid'], 'true');
  h.ids.pairConnect.listeners.click();
  assert.ok(h.ids.notice.textContent.includes('复制链接'));
  assert.equal(h.ids.pairLink.attributes['aria-invalid'], 'true');
  await h.advance(5000);
  assert.equal(h.requests.length, requestsBeforeInvalid, 'Old failed pairing backoff must stop after invalid submission');
  assert.ok(h.ids.notice.textContent.includes('复制链接'), 'Validation notice must not be overwritten by stale poll');

  vm.runInContext('requirePairing("请重新配对")', h.context);
  assert.equal(h.ids.pairLink.attributes['aria-invalid'], 'false');
  assert.equal(vm.runInContext('latestControlBudget', h.context), 10000);
}

async function hiddenHashchangeCancelsInFlightOldTokenPoll() {
  const h = harness(false, {hash: '#token=' + savedToken});
  const oldReq = h.pending('/api/status');
  assert.ok(oldReq);
  assert.equal(oldReq.options.signal.aborted, false);
  h.document.hidden = true;
  const freshToken = 'B'.repeat(43);
  h.context.location.hash = '#token=' + freshToken;
  h.events.hashchange();
  await flush();
  assert.equal(oldReq.options.signal.aborted, true, 'Background hashchange must abort in-flight old-token poll');
  assert.equal(vm.runInContext('token', h.context), freshToken);
}

async function hashchangeDuringInFlightSoundRestoresSoundSwitchState() {
  const h = harness(false, {hash: '#token=' + savedToken});
  await h.initial();
  h.ids.sound.checked = false;
  const change = h.ids.sound.listeners.change();
  const soundReq = h.pending('/api/sound');
  assert.equal(h.ids.sound.disabled, true);
  h.document.hidden = true;
  h.location.hash = '#token=' + 'K'.repeat(43);
  h.events.hashchange();
  await flush();
  assert.equal(h.ids.sound.disabled, false, 'Sound switch must unlock after hashchange cancels stale request');
  assert.equal(h.ids.sound.checked, true, 'Sound switch must roll back unconfirmed toggle');
  soundReq.done = true;
  soundReq.reject(Object.assign(Error('aborted'), {name: 'AbortError'}));
  await change;
  assert.equal(h.ids.sound.disabled, false);
  assert.equal(h.ids.sound.checked, true);
}

async function pagehideResetsPendingConnectAndRetryButtons() {
  const h = harness(false, {hash: ''});
  await h.respond(h.pending('/api/status'), {message: '尚未配对'}, 401);
  h.ids.pairLink.value = 'http://pc:8765/#token=' + savedToken;
  h.ids.pairConnect.listeners.click();
  assert.equal(h.ids.pairConnect.disabled, true);
  assert.equal(h.ids.pairConnect.textContent, '正在连接…');
  h.events.pagehide();
  await flush();
  assert.equal(h.ids.pairConnect.disabled, false);
  assert.equal(h.ids.pairConnect.textContent, '连接电脑');
}

async function hashchangeDuringPendingOrReconcilingControlKeepsControlsLockedUntilStatus() {
  const h = harness(false, {hash: '#token=' + savedToken});
  await h.initial();
  const click = h.button('pause').listeners.click();
  const ctrlReq = h.pending('/api/control');
  assert.ok(ctrlReq);
  const replacement = 'M'.repeat(43);
  h.location.hash = '#token=' + replacement;
  h.events.hashchange();
  await flush();
  assert.ok(h.buttons.every(b => b.disabled), 'Controls must stay locked until new token status reconciles');
  assert.equal(h.ids.forget.disabled, true, 'Forget must stay disabled while reconciling control');
  assert.equal(h.ids.commandState.textContent, '正在确认操作结果…');
  ctrlReq.done = true;
  ctrlReq.reject(Object.assign(Error('aborted'), {name: 'AbortError'}));
  await click;
  await h.respond(h.pending('/api/status'), state(15, true));
  assert.equal(h.button('resume').disabled, false);
  assert.equal(h.ids.forget.disabled, false);
  assert.equal(h.ids.commandState.textContent, '与电脑状态同步');
}

async function requirePairingClearsLingeringToastFromPreviousSession() {
  const h = harness(false, {hash: '#token=' + savedToken});
  await h.initial();
  const click = h.button('pause').listeners.click();
  await h.respond(h.pending('/api/control'), {ok: true, message: '暂停录制成功', state: state(2, true)});
  await click;
  assert.equal(h.ids.toast.classList.contains('show'), true);
  assert.equal(h.ids.toast.textContent, '暂停录制成功');
  await h.respond(h.pending('/api/status'), {message: '配对已重置'}, 401);
  assert.equal(h.ids.pairing.hidden, false);
  assert.equal(h.ids.toast.classList.contains('show'), false);
  assert.equal(h.ids.toast.textContent, '');
}

(async()=>{
  let failed = 0;
  const tests = [closeAndReopenBrowserAtRoot,cookieOnlyPairingWorksWithBlockedStorage,
    legacySessionPairingMigratesToPersistentStorage,originalFullLinkSurvivesBlockedStorage,
    invalidPairingOffersLinkInsteadOfReloadLoop,foreignPairingLinkIsNotSentToCurrentComputer,
    forgetClearsPairingOnlyAfterServerAcknowledges,failedForgetKeepsExistingPairing,
    forgettingDeviceCannotRaceRecordingOrLatePolling,lostConnectionMarksRetainedSizeAsOldData,
    restartedDesktopAcceptsLowerRevisionAndIgnoresOldInstance,hiddenPageStopsPollingAndImmediatelyResumes,
    deviceSleepExpiresStateEvenWhenMonotonicClockStops,networkBackoffAndManualReconnectRecoverPairing,
    oldUnauthorizedSoundResponseCannotEraseNewPairing,oldControlResponseCannotUnpairAfterDesktopResetAndReconnection,
    oldSuccessfulResponseCannotOverwriteStateAfterNewPairing,
    reconnectionUnlocksControlsImmediatelyWhileOldControlStillInFlight,
    forgetReceivingUnauthorizedTransitionsDirectlyToPairing,malformedPairingLinkShowsLocalizedError,
    enterKeyInPairingInputSubmitsLink,unauthorizedControlTransitionsToPairingWithoutDuplicateToast,
    schemelessForeignHostPortIsRejectedWithoutSendingToken,failedPairingConnectDoesNotShowDuplicateRetryButton,
    restrictedWebviewHistoryFailureDoesNotBreakPairing,schemelessIpv6ForeignLinkIsRejectedWithoutSendingToken,
    pairingRequiredUpdatesHintAndCommandState,zeroWidthCharactersInPastedPairingLinkAreCleaned,
    requirePairingClearsPreviousSessionDashboardData,dirtyUrlHashTokenIsClearedOnBootAndSchemelessPathLinkWorks,
    hashchangeWithNewTokenReconnectsAutomatically,imeComposingEnterDoesNotSubmitPairingLink,
    forgetShowsPendingTextAndSurfacesServerError,
    editingPairingLinkClearsLocalValidationNoticeButKeepsResetNotice,
    hashchangeDisablesConnectButtonAndValidationMarksAriaInvalid,
    themeToggleUpdatesAriaStateAndFullwidthSpaceInLinkIsCleaned,
    stuckRetryButtonResetsWhenBackgrounded,
    stuckPairConnectButtonResetsWhenBackgrounded,
    forgettingDeviceBlocksResumeAndOfflinePolling,
    hashchangeClearsPendingUiAndDisablesRetryWhenOffline,
    invalidLinkDuringPairingBackoffStopsOldPollingAndKeyCode229Ignored,
    hiddenHashchangeCancelsInFlightOldTokenPoll,
    hashchangeDuringInFlightSoundRestoresSoundSwitchState,
    pagehideResetsPendingConnectAndRetryButtons,
    hashchangeDuringPendingOrReconcilingControlKeepsControlsLockedUntilStatus,
    requirePairingClearsLingeringToastFromPreviousSession];
  for (const test of tests) {
    try {await test();console.log('PASS',test.name);} catch(error){failed++;console.error('FAIL',test.name,error.message);}
  }
  if (failed) process.exitCode = 1;
})().catch(error=>{console.error(error);process.exitCode=1;});
