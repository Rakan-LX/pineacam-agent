// Offline interoperability probe. Use an external pristine BotMux v3.85.0
// source archive, its recursive GitHub tree, Node 24 and an absolute Python path.
// No daemon, app credentials, open port, real message or camera is involved.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { isAbsolute, resolve, sep } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const { BOTMUX_SOURCE_DIR, BOTMUX_TREE, TEST_PYTHON } = process.env;
assert.ok(BOTMUX_SOURCE_DIR && BOTMUX_TREE && TEST_PYTHON && isAbsolute(TEST_PYTHON),
  'Set BOTMUX_SOURCE_DIR, BOTMUX_TREE, and TEST_PYTHON. See docs/delivery-live.md.');
const home = pathToFileURL(resolve(BOTMUX_SOURCE_DIR) + sep);
const cwd = fileURLToPath(new URL('../', import.meta.url));
const tree = JSON.parse(readFileSync(BOTMUX_TREE, 'utf8'));
assert.equal(tree.sha, '1954692c2d39968f1bd370d3313cc8dcce1ac7c9');
assert.equal(tree.truncated, false);
const entries = tree.tree.filter(k => k.path.startsWith('src/') && k.type === 'blob')
  .map(k => [k.path, k.sha]).sort();
assert.equal(createHash('sha256').update(JSON.stringify(entries)).digest('hex'),
  '7413ab777396872028bfca9452d705b0c806a6dddf76b49722f948a76028378f');
const manifest = new Map(entries);
const checked = new Set();

// The gateway accepts explicit registry, service, token and transport callbacks.
// Block the production defaults at import time as well as injecting the fixtures.
const blocked = new Map([
  ['src/services/plugin-registry-store.ts', 'readPluginRegistry'],
  ['src/core/plugins/service-manager.ts', 'readPluginServiceState'],
  ['src/core/plugins/card-actions/auth.ts', 'readPluginCardActionToken'],
  ['src/core/loopback-fetch.ts', 'loopbackFetch'],
]);
registerHooks({
  resolve(name, context, next) {
    if (name.startsWith('node:')) return next(name, context);
    const url = new URL(name, context.parentURL);
    assert.ok(url.href.startsWith(home.href), name);
    if (url.pathname.endsWith('.js')) url.pathname = url.pathname.slice(0, -3) + '.ts';
    const path = url.href.slice(home.href.length);
    if (blocked.has(path)) {
      const code = 'export function ' + blocked.get(path) + '(){throw Error("Unexpected live dependency")}';
      return { url: 'data:text/javascript,' + encodeURIComponent(code), shortCircuit: true };
    }
    const bytes = readFileSync(url);
    const sha = createHash('sha1').update('blob ' + bytes.length + '\0').update(bytes).digest('hex');
    assert.equal(sha, manifest.get(path), path);
    checked.add(path);
    return { url: url.href, shortCircuit: true };
  },
});
const upstream = path => import(new URL('src/' + path + '.ts', home));
const rr = await upstream('adapters/backend/remote-runner-protocol');
const rc = await upstream('adapters/backend/remote-runner-config');
const { RemoteRunnerBackend } = await upstream('adapters/backend/remote-runner-backend');
const { findDisallowedCardCallback } = await upstream('core/card-callback-policy');
const { createPluginCardActionGateway, createPluginCardCallbackPolicy } =
  await upstream('core/plugins/card-actions/gateway');

const env = { PYTHONUTF8: '1' };
for (const name of ['SystemRoot', 'TEMP', 'TMP']) {
  if (process.env[name]) env[name] = process.env[name];
}
const program = ['-B', 'tests/probe_botmux_runner.py'];
const fixture = mode => execFileSync(TEST_PYTHON, [...program, mode],
  { cwd, env, encoding: 'utf8', timeout: 8000 }).trim();
const events = fixture('--demo').split(/\r?\n/).map(line => rr.parseRemoteRunnerEventLine(line));
assert.deepEqual(events.map(k => k?.type), ['hello', 'ready', 'status', 'final', 'status']);
const config = rc.normalizeRemoteRunnerConfig({
  expectedProvider: 'delivery-offline', requiredCapabilities: ['start', 'turn', 'status'],
  handshakeTimeoutMs: 5000, operationTimeoutMs: 3000,
});
const app = 'cli_offline_notification';
const text = '今天有快递送来，请让快递员放在门口的置物凳上，放置后核实位置。';
const caller = { requestUserOpenId: 'ou_offline_owner', requestLarkAppId: app, senderType: 'user' };
const wrapped = '<session_id>fixture</session_id>\n\n<user_message>\n' + text +
  '\n</user_message>\n\n<sender type="user" open_id="ou_offline_owner" />';
for (const content of [text, wrapped]) {
  const runner = new RemoteRunnerBackend(config, 'fixture');
  const timeout = setTimeout(() => { runner.kill(); throw Error('Runner timeout'); }, 13000);
  try {
    runner.spawn(TEST_PYTHON, [...program, '--fixture-stdio'], { cwd, cols: 120, rows: 40, env });
    await runner.waitUntilReady();
    const done = new Promise(resolve => {
      runner.onTurnFinal((reply, id) => resolve({ reply, id }));
      runner.onTurnFailure(() => resolve({ error: 'Runner rejected fixture' }));
    });
    const turn = { turnId: 'om_offline_turn', content, trustedCaller: caller };
    assert.ok((await runner.submitTurn(turn)).submitted);
    const result = await done;
    assert.ok(!result.error, result.error);
    assert.equal(result.id, turn.turnId);
    assert.match(result.reply, /已保存/);
  } finally {
    clearTimeout(timeout);
    runner.kill();
  }
}
console.log('Remote Runner passed for plain and host-wrapped synthetic messages.');

// Replay the Python exchange through the actual routing gateway. Intercept the
// outbound POST and require an exact match with the request Python processed.
const steps = JSON.parse(fixture('--emit-exchange'));
const actions = ['delivery.standby', 'delivery.start', 'delivery.stop'];
assert.deepEqual(steps.map(k => k.request.actionName), actions);
const id = 'delivery-offline';
const endpoint = '/botmux/card-actions/v1';
const record = { id, contributions: { cardActions: { schemaVersion: 1, actions, endpoint } } };
const policy = createPluginCardCallbackPolicy([record], id);
let index = 0;
const gateway = createPluginCardActionGateway({
  resolvePluginIds: appId => appId === app ? [id] : [],
  readRegistry: () => ({ plugins: { [id]: record } }),
  readServiceState: pluginId => ({ pluginId, status: 'online', port: 18001 }),
  readToken: () => 'offline-fixture-token',
  resolvePrivileges: () => ({ canOperate: true, canTalk: true }),
  log: { info() {}, warn: assert.fail, error: assert.fail },
  async request(url, init) {
    const { request, response } = steps[index];
    assert.equal(url, 'http://127.0.0.1:18001' + endpoint);
    assert.equal(init.method, 'POST');
    assert.equal(init.headers.authorization, 'Bearer offline-fixture-token');
    assert.deepEqual(JSON.parse(init.body), request);
    index++;
    return Response.json(response);
  },
});
for (const { card, request, response } of steps) {
  assert.ok(findDisallowedCardCallback(card, 'card'));
  assert.ok(!findDisallowedCardCallback(card, 'card', policy));
  assert.ok(card.body.elements[0].text.content.includes(text));
  const values = card.body.elements.filter(k => k.tag === 'button').map(k => k.behaviors[0].value);
  const value = values.find(v => v.action === request.actionName);
  assert.ok(value);
  const event = {
    event_id: request.eventId, context: request.context, operator: request.operator,
    action: { tag: 'button', value },
  };
  const before = index;
  assert.equal(await gateway.dispatch(event, 'cli_unrelated'), undefined);
  assert.equal(index, before);
  const ack = await gateway.dispatch(event, app);
  assert.equal(index, before + 1);
  assert.equal(ack.toast.type, 'success');
  assert.equal(ack.card.type, 'raw');
  assert.deepEqual(ack.card.data, response.ack.card);
  if (index < steps.length) assert.deepEqual(ack.card.data, steps[index].card);
}
assert.equal(index, 3);
console.log('Card gateway passed for standby, start, stop and cross-app isolation.');
console.log('Verified upstream source files:', checked.size);
