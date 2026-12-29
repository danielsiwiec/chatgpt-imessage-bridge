// Run in Node 24 with an in-memory database and a closed, synthetic fetch.
import assert from 'node:assert/strict'
import { createHmac, randomBytes, randomUUID } from 'node:crypto'
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { runInNewContext } from 'node:vm'

const root = process.argv[2] || import.meta.dirname
const file = (name) => readFileSync(join(root, name), 'utf8')
let source = file('worker/index.js')
const sql = new DatabaseSync(':memory:')
for (const name of readdirSync(join(root, 'drizzle')).filter((f) => f.endsWith('.sql')).sort())
  sql.exec(file('drizzle/' + name))
const owner = 'fixture-owner', device = randomUUID(), key = randomBytes(32)
const env = {
  BRIDGE_OWNER: owner,
  BRIDGE_DEVICE: JSON.stringify({ device, key: key.toString('base64') }),
  DB: { prepare(query) {
    const stmt = sql.prepare(query)
    return { bind: (...values) => ({
      first: () => stmt.get(...values) ?? null, run: () => ({ meta: stmt.run(...values) }),
    }) }
  } },
}
let t = 1800000000000, mode = 200
const now = () => t
const watch_id = randomUUID()
const watch = {
  status: 'pending', watch_id, expires_at: t + 600000,
  messages: [{ sent_at: new Date(t).toISOString(), text: 'private reply' }],
}
const callback = 'https://connectors.api.openai.com/webhook/mcp-events/' + randomUUID()
const secret = () => 'whsec_' + randomBytes(32).toString('base64')
const delivery = { mode: 'webhook', url: callback, secret: secret() }
const params = { name: 'reply.received', arguments: { watch_id }, delivery, cursor: null }
const sent = [], attempts = []
async function fakeFetch(url, options) {
  attempts.push(url)
  const event = JSON.parse(options.body)
  sent.push({ url, ...options, event })
  if (mode === 'timeout') return new Promise((_, reject) => options.signal.addEventListener('abort', reject))
  if (mode === 'bad') return Response.json({ challenge: randomUUID() })
  if (mode === 'offline') throw Error('unreachable')
  return Response.json({ challenge: event.challenge }, { status: mode })
}
function runtime({ realWatches = false } = {}) {
  const js = source.replace('export function createRelay', 'function createRelay')
    .replace('export default createRelay()', '')
  const setup = realWatches ? '' : 'watchStatus = mockWatch;'
  return runInNewContext(js + '\n' + setup + '({eventRPC,processEvents,createRelay,config,seal,open})', {
    Response, Request, URL, Headers, TextEncoder, TextDecoder, AbortController, crypto,
    btoa, atob, fetch: fakeFetch, setTimeout: (f) => setTimeout(f, 50), clearTimeout,
    mockWatch: async (_env, id) => id === watch_id ? watch : null,
  })
}
let api = runtime()
const rpc = async (method, p) => (await api.eventRPC({ jsonrpc: '2.0', id: 9,
  method: 'events/' + method, params: p }, env, now)).json()
const subscribe = (changes = {}) => rpc('subscribe', { ...params, ...changes })
const processOne = (current = env) => api.processEvents(current, now)
const rows = () => sql.prepare('SELECT * FROM reply_subscriptions').all()
const stop = () => rpc('unsubscribe', { ...params, delivery: { mode: 'webhook', url: callback } })
function verify(request, id, ...secrets) {
  assert.equal(request.url, callback)
  assert.equal(request.method, 'POST')
  assert.equal(request.redirect, 'manual')
  assert.equal(request.credentials, 'omit')
  const h = request.headers
  assert.equal(h['X-MCP-Subscription-Id'], id)
  assert.equal(h['Content-Type'], 'application/json')
  const actual = secrets.map((s) => 'v1,' + createHmac('sha256', Buffer.from(s.slice(6), 'base64'))
    .update(h['webhook-id'] + '.' + h['webhook-timestamp'] + '.' + request.body).digest('base64'))
  assert.equal(h['webhook-signature'], actual.join(' '))
}

const schemas = (await rpc('list')).result.events
assert.deepEqual(schemas.map((s) => s.name).sort(), ['conversation.reply', 'reply.received'])
const schema = schemas.find((s) => s.name === params.name)
assert.deepEqual(schema.delivery, ['webhook'])
assert.equal(schema.name, params.name)
assert.deepEqual(schema.inputSchema, schema.payloadSchema)
assert.deepEqual(schema.payloadSchema.required, ['watch_id'])
const unauthorized = new Request('https://fixture.invalid/mcp', { method: 'POST',
  headers: { 'oai-authenticated-user-id': 'different-owner' },
  body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'events/subscribe', params }) })
assert.equal((await api.createRelay({ legacyApi:true, now }).fetch(unauthorized, env)).status, 403)
for (const url of [
  'http://chatgpt.com/x', 'https://chatgpt.com.evil.invalid/x', 'https://chatgpt.com@127.0.0.1/',
  'https://api.openai.com:9999/x', 'https://sub.chatgpt.com/', 'https://chatgpt.com/path#fragment',
  'https://127.0.0.1/', 'https://[::1]/', 'https://chatgpt.com\\@private/path', 'https://user@chatgpt.com/',
  'https://connectors.api.openai.com.evil.invalid/', 'https://evilconnectors.api.openai.com/',
  'https://sub.connectors.api.openai.com/', 'https://connectors.api.openai.com./',
  'https://connectors.api.openai.com:8443/', 'https://connectors.api.openai.com@other.invalid/',
  'https://%63onnectors.api.openai.com/', 'https://connectors.api.openai.com/../rewrite',
  'https://connectors.api.openai.com/\tcontrol', 'https://connectors.api.openai.com/#fragment',
]) {
  assert.equal((await subscribe({ delivery: { ...delivery, url } })).error.code, -32015)
}
for (const value of ['', 'whsec_AA==', 'whsec_' + randomBytes(65).toString('base64'), 'whsec_' + '!'.repeat(44)])
  assert.equal((await subscribe({ delivery: { ...delivery, secret: value } })).error.code, -32602)
for (const args of [{ name: 'wrong' }, { arguments: {} }, { arguments: { watch_id, extra: 1 } },
  { arguments: { watch_id: randomUUID() } }, { ttlMs: -1 }, { cursor: 'stale' }])
  assert.equal((await subscribe(args)).error.code, -32602)
assert.equal(attempts.length, 0)
for (mode of ['bad', 302, 'timeout', 'offline', 500]) {
  const error = (await subscribe()).error
  assert.equal(error.code, -32015)
  assert.equal(error.data.reason, mode === 'timeout' ? 'timeout' : 'challenge_failed')
  assert.equal(rows().length, 0)
}
mode = 200
const subscribed = (await subscribe({ ttlMs: 50000 })).result
const { id } = subscribed
assert.deepEqual(subscribed, { id, cursor: null, refreshBefore: new Date(t + 50000).toISOString(), truncated: false })
const verification = sent.at(-1)
verify(verification, id, delivery.secret)
assert.equal(verification.event.type, 'verification')
assert.equal(Object.hasOwn(verification.event, 'data'), false)
for (const val of [delivery.url, delivery.secret, watch_id, 'private reply', owner, device])
  assert.equal(JSON.stringify(rows()).includes(val), false)
const count = sent.length
await processOne()
assert.equal(sent.length, count)
api = runtime()
const next = { ...delivery, secret: secret() }
assert.equal((await subscribe({ delivery: next, ttlMs: null })).result.id, id)
assert.equal(rows().length, 1)
assert.equal(sent.length, count)
t += 2000
watch.status = 'received'
mode = 503
await Promise.all([processOne(), processOne()])
assert.equal(sent.length, count + 1)
const first = sent.at(-1)
verify(first, id, next.secret, delivery.secret)
assert.deepEqual(first.event, { eventId: first.headers['webhook-id'], name: params.name,
  timestamp: watch.messages[0].sent_at, data: { watch_id }, cursor: null })
await processOne()
assert.equal(sent.length, count + 1)
mode = 200
t += 3000
await processOne()
assert.equal(sent.length, count + 2)
assert.equal(first.body, sent.at(-1).body)
assert.notEqual(first.headers['webhook-signature'], sent.at(-1).headers['webhook-signature'])
verify(sent.at(-1), id, next.secret, delivery.secret)
await subscribe()
await processOne()
assert.equal(sent.length, count + 2)
assert.deepEqual((await stop()).result, {})
assert.deepEqual((await stop()).result, {})
assert.equal(rows().length, 0)

for (mode of [410, 413, 301, 'offline']) {
  const failure = mode
  mode = 200
  await subscribe()
  mode = failure
  const n = sent.length
  for (let i = 0; i < 7; i++) {
    await processOne()
    t += 20000
  }
  assert.equal(sent.length - n, mode === 'offline' ? 5 : 1)
  await stop()
}
mode = 200
for (const kind of ['expired', 'cancelled', 'failed', 'tampered', 'revoked', 'unsubscribed']) {
  watch.status = 'received'
  watch.expires_at = t + 100000
  await subscribe({ ttlMs: 5000 })
  const n = sent.length
  if (kind === 'expired') t += 5100
  if (['cancelled', 'failed'].includes(kind)) watch.status = kind
  if (kind === 'tampered') sql.exec("UPDATE reply_subscriptions SET packet='bad'")
  if (kind === 'unsubscribed') await stop()
  await processOne(kind === 'revoked' ? { ...env, BRIDGE_OWNER: 'new-owner' } : env)
  assert.equal(sent.length, n)
  assert.equal(rows().length, 0)
}
assert.equal(sent.length, attempts.length)
console.log('PASS scoped reply events, signed challenge, rotation, encrypted state, callback safety, retries and cancellation')

// Exercise the actual MCP transport, owner checks, encrypted watch, device
// poll and callback dispatch. Only outbound HTTP is replaced in this fixture.
{
  const real = runtime({ realWatches: true })
  const relay = real.createRelay({ legacyApi:true, now, sleep: async (ms) => { t += ms } })
  const request = (path, body, headers = {}) => relay.fetch(
    new Request('https://fixture.invalid' + path, { method: 'POST', headers, body }), env,
  )
  const _meta = { 'io.modelcontextprotocol/protocolVersion': '2026-07-28' }
  const post = (method, params, viewer = owner) => request('/mcp', JSON.stringify({
    jsonrpc: '2.0', id: 'fixture', method, params,
  }), { 'Content-Type': 'application/json', ...(viewer && { 'oai-authenticated-user-id': viewer }) })
  async function mcp(method, params = {}) {
    const res = await post(method, params)
    assert.equal(res.status, 200)
    const body = await res.json()
    assert.equal(body.id, 'fixture')
    if (body.result && (method === 'server/discover' || params._meta))
      assert.equal(body.result.resultType, 'complete')
    return body
  }
  async function tool(name, args) {
    const { result } = await mcp('tools/call', { name, arguments: args, _meta })
    assert.equal(result.isError, false)
    const payload = result.structuredContent
    assert.deepEqual(result.content, [])
    if (args.status_only) assert.deepEqual(Object.keys(payload), ['data'])
    else assert.equal(payload.source, 'SMS')
    return payload.data
  }
  const discovery = (await mcp('server/discover')).result
  assert.ok(discovery.supportedVersions.includes(_meta['io.modelcontextprotocol/protocolVersion']))
  assert.deepEqual(discovery.capabilities.events, {})
  assert.deepEqual((await mcp('events/list', { _meta })).result.events, schemas)
  const selector = { chat_id: 7, service: 'sms' }
  const started = await tool('await_reply', selector)
  const args = { watch_id: started.watch_id }
  const event = { ...params, arguments: args, _meta }
  const register = (override = {}) =>
    mcp('events/subscribe', { ...event, delivery: { ...delivery, ...override } })
  const unregister = () =>
    mcp('events/unsubscribe', { ...event, delivery: { mode: 'webhook', url: callback } })
  async function diagnostic(last, status = 'pending') {
    const data = await tool('check_reply', { ...args, status_only: true })
    assert.deepEqual(data, { status, last_registration: last })
  }
  await diagnostic('not_observed')
  const before = sent.length
  for (const viewer of ['', 'different-owner']) {
    assert.equal((await post('events/subscribe', event, viewer)).status, 403)
    await diagnostic('not_observed')
  }
  // Decoders may silently ignore unused bits or accept mixed alphabets.
  // Use bytes that force both variant symbols into every encoded test key.
  const sample = (length) => {
    const bytes = randomBytes(length)
    bytes.set([0xfb, 0xff])
    bytes[length - 1] = 0
    return bytes.toString('base64')
  }
  const full = sample(64)
  for (const raw of [
    sample(23), sample(65), full.replace('+', '-'), full.replace('/', '_'),
    full.slice(0, -1), full.slice(0, -3) + 'B==', full.slice(0, -3) + 'B',
  ]) {
    assert.equal((await register({ secret: 'whsec_' + raw })).error.code, -32602)
    await diagnostic('invalid_secret')
  }
  assert.equal((await register({ url: 'https://chatgpt.com.evil.invalid/x' })).error.code, -32015)
  await diagnostic('untrusted_host')
  assert.equal((await register({ url: 'https://connectors.api.openai.com:1234/x' })).error.code, -32015)
  await diagnostic('invalid_url')
  assert.equal(sent.length, before)
  for (const [response, outcome] of [
    ['bad', 'challenge_failed'], [302, 'callback_redirect'], [403, 'callback_4xx'],
    [500, 'callback_5xx'], ['offline', 'callback_unreachable'], ['timeout', 'timeout'],
  ]) {
    mode = response
    assert.equal((await register()).error.data.reason, mode === 'timeout' ? 'timeout' : 'challenge_failed')
    await diagnostic(outcome)
    assert.equal(rows().length, 0)
  }

  mode = 200
  // Existing receivers still work. Only the dedicated connector origin is new.
  for (const host of ['chatgpt.com', 'api.openai.com']) {
    const url = 'https://' + host + '/mcp-events/' + randomUUID()
    assert.ok((await register({ url })).result.id)
    assert.equal(sent.at(-1).url, url)
    await mcp('events/unsubscribe', { ...event, delivery: { mode: 'webhook', url } })
    assert.equal(rows().length, 0)
  }
  const explicitTLS = callback.replace('connectors.api.openai.com', 'CONNECTORS.api.openai.com:443')
  const canonical = await register({ url: explicitTLS })
  verify(sent.at(-1), canonical.result.id, delivery.secret)
  const verifiedCount = sent.length
  assert.equal((await register()).result.id, canonical.result.id)
  assert.equal(sent.length, verifiedCount)
  assert.equal(rows().length, 1)
  await unregister()
  assert.equal(rows().length, 0)
  const urlSafe = (s) => s.replaceAll('+', '-').replaceAll('/', '_')
  const unpadded = (s) => s.replace(/=+$/, '')
  for (const raw of [sample(24), sample(32), unpadded(full), urlSafe(full), urlSafe(unpadded(sample(32)))]) {
    const secret = 'whsec_' + raw
    const { result } = await register({ secret })
    await diagnostic('verified')
    const verification = sent.at(-1)
    assert.match(verification.headers['webhook-id'], /^msg_verification_.+/)
    verify(verification, result.id, secret)
    assert.equal((await post('events/unsubscribe', event, 'different-owner')).status, 403)
    await diagnostic('verified')
    await unregister()
    await diagnostic('unsubscribed')
    assert.equal(rows().length, 0)
  }

  // A fast reply can already be queued before task registration starts.
  const c = await real.config(env)
  const devicePost = async (kind, data) => request('/bridge/' + kind,
    await real.seal(c.key, kind, { ...c.bind, ...data }))
  const poll = () => devicePost('poll', { time: ++t, challenge: randomUUID() })
  const response = await poll()
  assert.equal(response.status, 200)
  const assignment = await real.open(c.key, 'assignment', await response.text())
  const job = await real.open(c.key, 'job', assignment.packet)
  assert.equal(job.op, 'await_reply')
  assert.deepEqual({ ...job.args }, { ...selector, wait_ms: 0 })
  const message = { ...selector, id: 42, from_me: false, sent_at: new Date(t).toISOString(), text: 'private reply' }
  assert.equal((await devicePost('result', { ticket: job.ticket, deadline: job.deadline,
    data: { messages: [message], anchor_id: 41, truncated: false },
  })).status, 204)
  assert.deepEqual((await tool('check_reply', args)).messages, [message])
  await diagnostic('unsubscribed', 'received')
  const { result } = await register()
  await diagnostic('verified', 'received')
  const registered = sent.length
  const next = async () => {
    const response = await poll()
    assert.equal(response.status, 200)
    const assignment = await real.open(c.key, 'assignment', await response.text())
    return real.open(c.key, 'job', assignment.packet)
  }
  const second = await next()
  assert.equal(second.args.after_id, message.id)
  assert.equal(sent.length, registered + 1)
  const question = { ...message, id: 43, text: 'What time?', sent_at: new Date(t - 60000).toISOString() }
  assert.equal((await devicePost('result', { ticket: second.ticket, deadline: second.deadline,
    data: { messages: [question], anchor_id: message.id, truncated: false },
  })).status, 204)
  const last = await next()
  assert.equal(last.args.after_id, question.id)
  const received = await tool('check_reply', args)
  assert.deepEqual(received.messages, [message, question])
  assert.equal(received.anchor_id, 41)
  assert.equal((await devicePost('result', { ticket: last.ticket, deadline: last.deadline,
    data: { messages: [], anchor_id: question.id, truncated: false },
  })).status, 204)
  await next()
  assert.equal(sent.length, registered + 1)
  const delivered = sent.at(-1)
  verify(delivered, result.id, delivery.secret)
  assert.deepEqual(delivered.event, { eventId: delivered.headers['webhook-id'], name: event.name,
    timestamp: message.sent_at, data: args, cursor: null })
  await unregister()
  await diagnostic('unsubscribed', 'received')
  console.log('PASS MCP registration diagnostics, secret formats and early SMS reply through encrypted device polling')
}
