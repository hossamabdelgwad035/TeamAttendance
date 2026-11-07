const { test } = require('node:test');
const assert = require('node:assert/strict');
const { createGPSController } = require('../../app/static/attendance.js');

function harness(results) {
  const calls = [], posts = [], messages = [], busy = [];
  const options = {
    messages: {denied: 'translated denied', unavailable: 'translated unavailable', timeout: 'translated timeout',
      insecure: 'translated insecure', unsupported: 'translated unsupported', getting: 'translated getting',
      success: 'translated success', failed: 'translated failed', recordFailed: 'translated record failure'},
    geolocation: {
      getCurrentPosition(success, failure, settings) {
        calls.push(settings);
        const next = results.shift();
        if (next.error) failure({code: next.error}); else success(next);
      },
      watchPosition() { assert.fail('Continuous tracking is forbidden'); }
    },
    post: async payload => { posts.push(payload); },
    show: (text, failed) => messages.push({text, failed}),
    setBusy: value => busy.push(value)
  };
  return { options, calls, posts, messages, busy, controller: createGPSController(options) };
}
const position = () => ({coords: {latitude: 30, longitude: 31, accuracy: 50000}, timestamp: Date.now()});

test('success posts exactly the fresh browser result without an accuracy threshold', async () => {
  const h = harness([position()]);
  assert.equal(await h.controller.start('check_in'), true);
  assert.equal(h.posts.length, 1);
  assert.equal(h.posts[0].reported_accuracy_m, '50000');
  assert.equal(h.posts[0].gps_success, '1');
  assert.equal(h.posts[0].action, 'check_in');
  assert.deepEqual(h.calls[0], {enableHighAccuracy: true, maximumAge: 0, timeout: 15000});
  assert.deepEqual(h.busy, [true, false]);
});
for (const code of [1, 2, 3]) test(`GPS error ${code} blocks submission and offers retry`, async () => {
  const h = harness([{error: code}, position()]);
  assert.equal(await h.controller.start('check_out'), false);
  assert.equal(h.posts.length, 0);
  assert.equal(h.messages.at(-1).failed, true);
  assert.equal(h.messages.at(-1).text, {
    1: h.options.messages.denied,
    2: h.options.messages.unavailable,
    3: h.options.messages.timeout
  }[code]);
  assert.equal(await h.controller.retry(), true);
  assert.equal(h.calls.length, 2);
  assert.equal(h.posts.length, 1);
  assert.equal(h.posts[0].action, 'check_out');
});
test('unavailable geolocation does not fabricate or submit a location', async () => {
  const h = harness([]);
  h.options.geolocation = null;
  assert.equal(await h.controller.start('check_in'), false);
  assert.equal(h.posts.length, 0);
});
test('non-finite browser coordinates are rejected without submission', async () => {
  const p = position(); p.coords.latitude = NaN;
  const h = harness([p]);
  assert.equal(await h.controller.start('check_in'), false);
  assert.equal(h.posts.length, 0);
});
test('a concurrent second click cannot submit a duplicate request', async () => {
  const h = harness([]);
  let deliver;
  h.options.geolocation.getCurrentPosition = success => { deliver = success; };
  const first = h.controller.start('check_in');
  assert.equal(await h.controller.start('check_in'), false);
  deliver(position());
  assert.equal(await first, true);
  assert.equal(h.posts.length, 1);
});
test('retry after a server error obtains a new location again', async () => {
  const h = harness([position(), position()]);
  let attempts = 0;
  h.options.post = async () => { if (++attempts === 1) throw {safeMessage: 'أعد المحاولة'}; };
  assert.equal(await h.controller.start('check_out'), false);
  assert.equal(await h.controller.retry(), true);
  assert.equal(h.calls.length, 2);
});

test('insecure context has a distinct translated message and never requests location', async () => {
  const h = harness([]); h.options.secureContext = false;
  assert.equal(await h.controller.start('check_in'), false);
  assert.equal(h.messages.at(-1).text, h.options.messages.insecure);
  assert.equal(h.calls.length, 0); assert.equal(h.posts.length, 0);
});
