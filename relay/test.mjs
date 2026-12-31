// Node 24, synthetic data only. Every request goes directly to a Worker in memory.
import assert from 'node:assert/strict'
import { createCipheriv, createDecipheriv, randomBytes, randomUUID } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { DatabaseSync } from 'node:sqlite'
import { spawnSync } from 'node:child_process'
import { createRelay } from './worker/index.js'
const installed = createRelay({legacyApi:true})

const [, , flag, arg] = process.argv
if (flag !== undefined && (flag !== '--swift' || !arg))
  throw Error('Usage: node relay/test.mjs [--swift fixture]')

const sql = new DatabaseSync(':memory:')
sql.exec(readFileSync(new URL('drizzle/0000_bridge.sql', import.meta.url), 'utf8'))
sql.exec(readFileSync(new URL('drizzle/0001_watches.sql', import.meta.url), 'utf8'))
sql.exec(readFileSync(new URL('drizzle/0002_registration.sql', import.meta.url), 'utf8'))
sql.exec(readFileSync(new URL('drizzle/0003_conversations.sql', import.meta.url), 'utf8'))
sql.exec(readFileSync(new URL('drizzle/0004_unified.sql', import.meta.url), 'utf8'))
sql.exec(readFileSync(new URL('drizzle/0005_support.sql', import.meta.url), 'utf8'))
const mailbox = () => sql.prepare('SELECT * FROM bridge_mailbox').get()
const owner = 'fixture-owner-091'
const device = randomUUID()
const key = randomBytes(32)
const DB = {
  prepare(query) {
    const stmt = sql.prepare(query)
    return {
      bind(...args) {
        return {
          run: () => ({ meta: stmt.run(...args) }),
          first: () => stmt.get(...args) ?? null,
        }
      },
    }
  },
}
const registration = { device, key: key.toString('base64') }
const env = { DB, BRIDGE_OWNER: owner, BRIDGE_DEVICE: JSON.stringify(registration) }
const sending = { BRIDGE_ALLOW_SEND: '1' }
const who = { owner, device }
let time = 1800000000000
let asleep, failure
const worker = createRelay({legacyApi:true,
  now: () => time,
  async sleep(ms) {
    time += ms
    const step = asleep
    asleep = undefined
    // The Worker translates unexpected exceptions to messages_unavailable. Preserve
    // fixture assertion failures separately so that they cannot pass silently.
    try {
      await step?.()
    } catch (err) {
      failure = err
      throw err
    }
  },
})
async function request(route, body, viewer, overrides = {}, target = worker, signal) {
  const req = new Request('https://fixture.invalid' + route, {
    headers: viewer ? { 'oai-authenticated-user-id': viewer } : {},
    method: body === undefined ? 'GET' : 'POST',
    body,
    signal,
  })
  const response = await target.fetch(req, { ...env, ...overrides }, {})
  if (failure) throw failure
  return response
}
async function rpc(method, params, viewer = owner, overrides, target) {
  const res = await request(
    '/mcp',
    JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }),
    viewer,
    overrides,
    target,
  )
  assert.match(res.headers.get('cache-control'), /no-store/)
  const result = await res.json()
  assert.equal(result.id, 1)
  return result.result
}
function call(name, args, viewer, overrides) {
  return rpc('tools/call', { name, arguments: args }, viewer, overrides)
}
function error(result, message) {
  assert.strictEqual(result.isError, true)
  assert.deepEqual(result.structuredContent, { error: result.content[0].text })
  if (message) assert.equal(result.content[0].text, message)
}
function success(result) {
  assert.ok(!result.isError, result.content[0]?.text)
  assert.deepEqual(result.content, [])
  assert.ok(result.structuredContent?.data)
  return result.structuredContent
}

// Independent Node AES-GCM implementation of the bridge wire format.
const aad = (kind) => Buffer.from('imessage-bridge/1/' + kind)
function seal(kind, value, rawKey = key) {
  const iv = randomBytes(12)
  const enc = createCipheriv('aes-256-gcm', rawKey, iv)
  enc.setAAD(aad(kind))
  return Buffer.concat([iv, enc.update(JSON.stringify(value)), enc.final(), enc.getAuthTag()]).toString(
    'base64',
  )
}
function open(kind, packet, rawKey = key) {
  const bytes = Buffer.from(packet, 'base64')
  const dec = createDecipheriv('aes-256-gcm', rawKey, bytes.subarray(0, 12))
  dec.setAAD(aad(kind))
  dec.setAuthTag(bytes.subarray(-16))
  return JSON.parse(Buffer.concat([dec.update(bytes.subarray(12, -16)), dec.final()]).toString())
}
function damage(packet) {
  const bytes = Buffer.from(packet, 'base64')
  bytes[12] ^= 1
  return bytes.toString('base64')
}
const challenge = () => ({ ...who, time, challenge: randomUUID() })
const poll = (packet, viewer, overrides) => request('/bridge/poll', packet, viewer, overrides)
const submit = (packet) => request('/bridge/result', packet)
async function check(response, status) {
  const res = await response
  assert.equal(res.status, status)
  assert.equal(await res.text(), '')
}
function assertPrivate() {
  const row = mailbox()
  const serialized = JSON.stringify(row)
  for (const forbidden of [
    owner,
    device,
    registration.key,
    'Fixture text',
    '"short_code"',
    '"sms_address"',
    '"recipient"',
    '"contact"',
    'Fixture query',
    'Fixture person',
    'fixture@example.invalid',
  ]) {
    assert.ok(!serialized.includes(forbidden), 'plaintext in mailbox')
  }
}
async function claim() {
  const row = mailbox()
  assert.equal(row.state, 'queued')
  assertPrivate()
  const params = challenge()
  const packet = seal('poll', params)
  const assigned = await poll(packet)
  assert.equal(assigned.status, 200)
  assert.match(assigned.headers.get('cache-control'), /no-store/)
  assert.deepEqual(open('assignment', await assigned.text()), {
    ...who,
    challenge: params.challenge,
    packet: row.packet,
  })
  assert.equal(mailbox().state, 'claimed')
  assert.equal(mailbox().packet, '')
  await check(poll(packet), 409)
  await check(poll(seal('poll', challenge())), 409)
  const job = open('job', row.packet)
  assert.equal(job.owner, owner)
  assert.equal(job.device, device)
  assert.equal(job.ticket, row.ticket)
  assert.equal(job.deadline, row.deadline)
  return job
}
const answer = ({ ticket, deadline }, fields) => ({ ...who, ticket, deadline, ...fields })

const statusFlags = {
  read_access: true,
  contacts_access: false,
  writes_enabled: false,
  send_policy: 'chat_review',
  reactions_enabled: false,
}

const blank = { BRIDGE_OWNER: undefined, BRIDGE_DEVICE: undefined }
for (const viewer of [owner, 'another-viewer']) {
  const response = await request('/setup', undefined, viewer, blank, installed)
  assert.equal(response.status, 200)
  assert.equal(response.headers.get('cache-control'), 'private, no-store')
  assert.deepEqual(await response.json(), { owner: viewer })
}
for (const viewer of ['', 'two,viewers', 'bad viewer', 'x'.repeat(257)])
  await check(request('/setup', undefined, viewer, blank), 403)
for (const config of [
  {},
  { BRIDGE_OWNER: undefined },
  { BRIDGE_DEVICE: undefined },
  { ...blank, BRIDGE_OWNER: '' },
  { ...blank, BRIDGE_DEVICE: null },
])
  await check(request('/setup', undefined, owner, config), 403)
await check(request('/setup?owner=anything', undefined, owner, blank), 403)
await check(request('/setup', '{}', owner, blank), 405)
await check(request('/', undefined, owner, blank), 403)
await check(request('/missing', undefined, owner), 404)
await check(request('/mcp', undefined, owner), 405)
for (const config of [
  blank,
  { BRIDGE_OWNER: null },
  { BRIDGE_OWNER: ' ' },
  { DB: undefined },
  { DB: {} },
  { BRIDGE_DEVICE: registration },
  { BRIDGE_DEVICE: 'not JSON' },
]) {
  assert.deepEqual(await rpc('tools/list', {}, '', config), { tools: [] })
  error(await call('recent_messages', {}, owner, config))
  await check(poll(seal('poll', challenge()), undefined, config), 403)
}
for (const invalid of [
  { owner: 'other' },
  { device: randomUUID() },
  { time: time - 15001 },
  { time: time + 15001 },
  { challenge: 'bad' },
])
  await check(poll(seal('poll', { ...challenge(), ...invalid })), 403)
for (const packet of [
  seal('poll', challenge(), randomBytes(32)),
  damage(seal('poll', challenge())),
  seal('result', challenge()),
  'x'.repeat(2049),
  'invalid',
])
  await check(poll(packet), 403)
await check(submit(seal('poll', challenge())), 403)
assert.equal(mailbox(), undefined)
console.log(
  'PASS setup returns only the current visitor ID before configuration, closed default and packet authentication',
)

asleep = async () => {
  error(await call('find_conversations', {}), 'messages_busy')
  await check(submit(seal('result', answer(mailbox(), { data: statusFlags }))), 409)
  const job = await claim()
  const value = answer(job, { error: 'access_denied' })
  await check(submit(seal('result', { ...value, owner: 'other' })), 403)
  await check(submit(seal('result', { ...value, device: randomUUID() })), 403)
  await check(submit(damage(seal('result', value))), 403)
  await check(submit(seal('result', { ...value, ticket: randomUUID() })), 409)
  await check(submit(seal('result', { ...value, deadline: job.deadline - 1 })), 409)
  assert.equal(mailbox().state, 'claimed')
  await check(submit(seal('result', value)), 204)
}
error(await call('connection_status', {}), 'access_denied')
for (const invalid of [
  { ticket: randomUUID() },
  { owner: 'wrong' },
  { device: randomUUID() },
  { deadline: time },
  { data: null },
]) {
  asleep = async () => {
    const job = await claim()
    const packet = seal('result', answer(job, { data: statusFlags, ...invalid }))
    sql.prepare("UPDATE bridge_mailbox SET state='done', packet=?").run(packet)
  }
  error(await call('connection_status', {}), 'messages_unavailable')
  assert.equal(mailbox(), undefined)
}
const start = time
error(await call('connection_status', {}), 'messages_offline_or_timed_out')
assert.equal(time - start, 10000)
assert.equal(mailbox(), undefined)
asleep = async () => {
  const job = await claim()
  time = job.deadline
  await check(submit(seal('result', answer(job, { data: statusFlags }))), 409)
  await check(poll(seal('poll', challenge())), 204)
  assert.equal(mailbox(), undefined)
}
error(await call('connection_status', {}), 'messages_offline_or_timed_out')
assert.equal(mailbox(), undefined)
console.log('PASS busy, error propagation, ticket and deadline checks, offline and expired cleanup')

const incoming = { from_me: false, sent_at: '2024-02-01T16:12:00-08:00', text: 'Fixture text\n\t🎈' }
const outgoing = { from_me: true, sent_at: '2024-02-01T16:00:00.123Z', text: '🎈'.repeat(1501) }
const inboxPollPacket = () => seal('poll', challenge())
const inboxMasks = {
  sender: '…0123',
  sender_name: 'Fixture person',
  peer: '[email]',
  chat_name: 'Fixture title',
}
const incomingRow = { ...incoming, ...inboxMasks, id: 101, chat_id: 7, unread: true }
const outgoingRow = { ...outgoing, id: 99, chat_id: 7, peer: '…0123', chat_name: 'Fixture person' }
const chat = {
  id: 7,
  last_message_at: incoming.sent_at,
  name: 'Fixture person',
  unread: true,
  peer: '…0123',
  is_group: false,
}
const preview = { ...incoming, id: 101, sender: '…0123', sender_name: 'Fixture person', unread: true }
const direct = { ...chat, preview }
const group = {
  id: 8,
  is_group: true,
  name: 'Fixture team',
  last_message_at: outgoing.sent_at,
  preview: { ...outgoing, id: 99, text: '🎈'.repeat(240) },
}
const receivedGroup = {
  id: 8,
  is_group: true,
  name: 'Fixture team',
  last_message_at: incoming.sent_at,
  preview: { ...preview, id: 100, unread: false, sender: '[email]', sender_name: 'Other person' },
}
const defaults = {
  recent: { direction: 'received', limit: 1 },
  conversations: { direction: 'both', limit: 5 },
}
const scopedDefaults = { direction: 'both', limit: 5 }
const isScoped = (op, args) =>
  op === 'recent' && (args?.contact !== undefined || args?.chat_id !== undefined || args?.sms_address !== undefined)
const byName = { contact: 'Fixture Person' }
const scopedRow = { ...incomingRow, peer: '…0123', chat_name: 'Fixture person' }
const scopedPage = { messages: [scopedRow], truncated: false }
const choices = [
  { id: 7, name: 'Fixture Person', peer: '…0123' },
  { id: 8, name: 'Fixture Person B', peer: '[email]' },
]
const ambiguous = { messages: [], truncated: false, resolution: 'ambiguous', candidates: choices }
const missing = { messages: [], truncated: false, resolution: 'not_found', candidates: [] }
const incomplete = { ...missing, truncated: true, resolution: 'incomplete' }
const inboxCases = [
  ['status', {}, statusFlags],
  ['recent', {}, { messages: [incomingRow], truncated: true }],
  [
    'recent',
    { ...byName, direction: 'received', limit: 5 },
    { messages: Array.from({ length: 5 }, (_, i) => ({ ...scopedRow, id: 101 - i })), truncated: true },
  ],
  ['recent', { chat_id: 7 }, scopedPage],
  ['unread', { chat_id: 7, limit: 1 }, { messages: [incomingRow] }],
  [
    'list',
    { match: 'Fi', limit: 20 },
    { chats: [chat, { id: 8, last_message_at: outgoing.sent_at }], truncated: false },
  ],
  ['conversations', {}, { chats: [direct, group], truncated: true }],
  ['history', { chat_id: 7, before_id: 101, limit: 20 }, { messages: [outgoingRow] }],
  ['search', { query: 'Fixture text', chat_id: 7, limit: 1 }, { messages: [incomingRow] }],
]
const publicNames = {
  status: 'connection_status',
  recent: 'recent_messages',
  unread: 'unread_messages',
  list: 'find_conversations',
  history: 'conversation_history',
  search: 'search_imessages',
  draft: 'prepare_imessage',
  submit_draft: 'send_imessage',
  attachment_chunk: 'read_attachment',
  await_reply: 'await_reply',
  check_reply: 'check_reply',
  cancel_reply: 'cancel_reply',
  file_draft: 'prepare_attachment',
  submit_file: 'send_attachment',
}
const smsNames = { sms_draft: 'prepare_sms', submit_sms: 'send_sms', check_sms_send: 'check_sms_send' }
// The fixtures describe the expected private job. Both views use the same
// public tool and the view selector must never travel to the reader.
const callInbox = (op, args, viewer = owner, settings = sending) =>
  op === 'conversations'
    ? call('recent_messages', { view: 'conversations', ...args }, viewer, settings)
    : call(publicNames[op] ?? smsNames[op], args, viewer, settings)
const writes = new Set(['prepare_imessage', 'send_imessage', 'prepare_attachment', 'send_attachment'])
const withoutSMS = (tool) => !Object.values(smsNames).includes(tool.name)
const withSMS = (tool) => !withoutSMS(tool)
const conversationTools = ['subscribe_conversation', 'pending_replies', 'acknowledge_replies', 'unsubscribe_conversation']
const catalog = await rpc('tools/list', {}, '', sending, installed)
assert.deepEqual(catalog.tools.map((t) => t.name).sort(), [...Object.values(publicNames), ...conversationTools].sort())
for (const op of Object.keys(publicNames))
  error(await call(op, {}, owner, sending), 'invalid_or_disabled_operation')
error(await call('conversations', {}, owner, sending), 'invalid_or_disabled_operation')
for (const t of catalog.tools) {
  assert.equal(t.outputSchema.properties.data.type, 'object')
  if (conversationTools.includes(t.name)) {
    assert.equal(t.annotations.readOnlyHint, t.name === 'pending_replies')
    assert.equal(t.annotations.destructiveHint, t.name === 'unsubscribe_conversation')
    assert.equal(t.inputSchema.additionalProperties, false)
    assert.deepEqual(t.inputSchema.required, t.name === 'acknowledge_replies' ? ['chat_id', 'cursor'] : ['chat_id'])
    assert.deepEqual(t.inputSchema.properties.service.enum, ['imessage', 'sms'])
    assert.equal(t.inputSchema.properties.chat_id.minimum, 1)
    continue
  }
  if (t.name === 'check_reply' || t.name === 'cancel_reply') {
    assert.equal(t.annotations.readOnlyHint, t.name === 'check_reply')
    assert.deepEqual(t.inputSchema.required, ['watch_id'])
    assert.equal(t.inputSchema.properties.watch_id.format, 'uuid')
    continue
  }
  if (t.name === 'await_reply') {
    assert.ok(!t.annotations.readOnlyHint && !t.annotations.destructiveHint && !t.annotations.openWorldHint)
    assert.deepEqual(Object.keys(t.inputSchema.properties).sort(), ['after_id', 'chat_id', 'service', 'timeout_seconds'])
    assert.deepEqual(t.inputSchema.properties.timeout_seconds, { type: 'integer', minimum: 1, maximum: 900, default: 300 })
    assert.match(t.description, /explicitly asks to wait/)
    assert.match(t.description, /Never send or resend/)
    continue
  }
  if (t.name.endsWith('_attachment')) {
    const reading = t.name === 'read_attachment'
    const sendingFile = t.name === 'send_attachment'
    assert.equal(t.annotations.readOnlyHint, reading)
    assert.equal(t.annotations.destructiveHint, sendingFile)
    assert.equal(t.annotations.openWorldHint, sendingFile)
    assert.equal(t.inputSchema.additionalProperties, false)
    assert.ok(t.inputSchema.required.includes('service'))
    if (reading) {
      assert.deepEqual(t.inputSchema.required, ['service', 'message_id', 'attachment_id'])
    } else {
      for (const part of ['confirmation_name alone', 'explicit yes', 'without review', 'Never retry'])
        assert.ok(t.description.includes(part))
      if (!sendingFile) {
        assert.deepEqual(t._meta['openai/fileParams'], ['file'])
        const file = t.inputSchema.properties.file
        assert.deepEqual(Object.keys(file.properties).sort(), ['download_url', 'file_id', 'file_name', 'mime_type'])
        assert.deepEqual(file.required, ['download_url', 'file_id'])
      }
    }
    continue
  }
  if (t.name === 'send_imessage' || t.name === 'prepare_imessage') {
    if (t.name === 'prepare_imessage') {
      assert.match(t.description, /pass contact directly/)
      assert.match(t.description, /No separate directory search/)
      assert.match(t.inputSchema.properties.contact.description, /existing one-to-one/)
    }
    assert.match(t.description, /In chat or voice/)
    assert.match(t.description, /confirmation_name alone/)
    assert.match(t.description, /every group member/)
    assert.match(
      t.description,
      /Never show or speak an address unless no name is available or disambiguation requires it/,
    )
    assert.match(t.description, /shortest distinguishing suffix/)
    assert.equal(Object.hasOwn(t.inputSchema.properties, 'confirmation_name'), false)
    assert.match(t.description, /entire exact text verbatim/)
    assert.match(t.description, /explicit yes/)
    assert.match(t.description, /without review/)
    assert.match(t.description, /Never retry/)
    assert.equal(t.inputSchema.additionalProperties, false)
    assert.equal(t.annotations.readOnlyHint, false)
    assert.equal(t.annotations.destructiveHint, t.name === 'send_imessage')
    assert.equal(t.annotations.openWorldHint, t.name === 'send_imessage')
    assert.equal(t.annotations.idempotentHint, false)
    continue
  }
  assert.ok(
    t.annotations.readOnlyHint && !t.annotations.destructiveHint && !t.inputSchema.additionalProperties,
  )
  assert.match(t.description, /iMessage/)
  assert.doesNotMatch(t.description, /fictional|sample|simulat/i)
  const { properties, required } = t.inputSchema
  if (t.name === 'connection_status') {
    assert.deepEqual(properties, {})
    continue
  }
  assert.match(t.description, /service=sms/)
  assert.deepEqual(properties.service.enum, ['imessage', 'sms'])
  assert.equal(properties.service.default, 'imessage')
  assert.ok(!required.includes('service'))
  if (t.name !== 'recent_messages') {
    assert.ok(!Object.hasOwn(properties, 'view'))
    assert.ok(!Object.hasOwn(properties, 'contact'))
    assert.ok(!Object.hasOwn(properties, 'sms_address'))
    continue
  }
  assert.deepEqual(required, [])
  assert.deepEqual(Object.keys(properties).sort(), [
    'chat_id', 'contact', 'direction', 'limit', 'service', 'sms_address', 'view',
  ])
  assert.equal(properties.sms_address.type, 'string')
  assert.match(t.description, /send_status/)
  assert.match(t.description, /Only delivered indicates delivery/)
  assert.match(t.description, /Never resend/)
  assert.equal(properties.contact.type, 'string')
  assert.equal(properties.contact.minLength, 2)
  assert.equal(properties.contact.maxLength, 128)
  assert.equal(properties.chat_id.type, 'integer')
  assert.equal(properties.chat_id.minimum, 1)
  assert.equal(properties.chat_id.maximum, Number.MAX_SAFE_INTEGER)
  assert.deepEqual([...properties.view.enum].sort(), ['conversations', 'messages'])
  assert.equal(properties.view.default, 'messages')
  assert.deepEqual([...properties.direction.enum].sort(), ['both', 'received', 'sent'])
  assert.ok(!Object.hasOwn(properties.direction, 'default'))
  assert.ok(!Object.hasOwn(properties.limit, 'default'))
  assert.equal(properties.limit.minimum, 1)
  assert.equal(properties.limit.maximum, 20)
}
assert.deepEqual((await rpc('initialize', {}, '', sending)).serverInfo, {
  name: 'imessage',
  version: '4.1.0',
})
assert.deepEqual((await rpc('server/discover', {}, '', sending)).capabilities, { tools: {}, events: {} })
assert.deepEqual(await rpc('ping', {}, '', sending), {})
await check(
  request('/mcp', JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }), '', sending),
  202,
)
await check(
  request('/mcp', JSON.stringify({ jsonrpc: '2.0', method: 'tools/list' }), 'another-viewer', sending),
  403,
)
{
  const url = '/'
  const response = await request(url, undefined, owner, sending, installed)
  assert.equal(response.status, 200)
  assert.match(response.headers.get('content-security-policy'), /default-src 'none'/)
  assert.match(response.headers.get('cache-control'), /no-store/)
  const content = await response.text()
  assert.match(content, /<title>iMessage<\/title>/)
  assert.doesNotMatch(content, /<script|https?:|Fixture/i)
  assert.match(content, /Sending is enabled at the relay/)
  assert.match(await (await request(url, undefined, owner)).text(), /read-only/)
  for (const viewer of ['', 'another-viewer']) await check(request(url, undefined, viewer, sending), 403)
}
for (const viewer of ['', 'another-viewer'])
  for (const [op, args] of inboxCases) error(await callInbox(op, args, viewer), 'owner_required')
for (const settings of [
  undefined,
  null,
  {},
  { ...registration, other: 1 },
  { ...registration, key: randomBytes(31).toString('base64') },
  { ...registration, device: 'bad' },
  { ...registration, key: 'bad' },
]) {
  const bad = { ...sending, BRIDGE_DEVICE: JSON.stringify(settings) }
  assert.deepEqual((await rpc('tools/list', {}, '', bad)).tools, [])
  error(await call('recent_messages', { view: 'conversations' }, owner, bad), 'invalid_or_disabled_operation')
  error(await call('recent_messages', {}, owner, bad), 'invalid_or_disabled_operation')
  await check(poll(inboxPollPacket(), undefined, bad), 403)
}
for (const [op, args] of [
  ['status', { limit: 1 }],
  ['recent', { match: 'Fi' }],
  ['list', { query: 'query' }],
  ['unread', { match: 'A' }],
  ['history', {}],
  ['history', { chat_id: 7, before_id: true }],
  ['search', {}],
  ['search', { query: 'Q', before_id: 2 }],
  ['conversations', { chat_id: 1 }],
  ['conversations', { match: 'Fi' }],
  ['list', { direction: 'both' }],
  ['conversations', byName],
  ['recent', { ...byName, chat_id: 7 }],
  ['recent', { view: 'messages', ...byName, chat_id: 7 }],
  ...inboxCases
    .filter(([op]) => !Object.hasOwn(defaults, op))
    .map(([op, args]) => [op, { ...args, ...byName }]),
  ...[
    null,
    true,
    8,
    [],
    {},
    ['Person'],
    '',
    ' ',
    'A',
    'A B',
    '...',
    'A-S',
    'a\u0301',
    '_Al',
    'Al\n',
    'A\tB',
    'Al\u202e',
    '+12025550123',
    'Zoë1',
    'test@example.invalid',
    'Zoë 🎈',
    'Al\ud800',
    'a'.repeat(129),
  ].map((contact) => ['recent', { contact }]),
  ['unread', { direction: 'received' }],
  ['history', { chat_id: 7, direction: 'sent' }],
  ...inboxCases
    .filter(([op]) => !Object.hasOwn(defaults, op))
    .map(([op, args]) => [op, { ...args, view: 'messages' }]),
  ...[
    null,
    true,
    1,
    [],
    {},
    ['conversations'],
    '',
    'all',
    'conversation',
    'Messages',
    'messages ',
    ' conversations',
    '__proto__',
  ].map((view) => ['recent', { view }]),
  ...[true, 1.5, 0, 21, '1', null].flatMap((limit) => Object.keys(defaults).map((op) => [op, { limit }])),
  ...[
    null,
    false,
    1,
    [],
    {},
    ['sent'],
    '',
    'all',
    'Received',
    'received ',
    ' sent',
    'inbound',
    'both\n',
    '__proto__',
  ].flatMap((direction) => Object.keys(defaults).map((op) => [op, { direction }])),
  ...[true, 1.5, 0, -1, 2 ** 53, '1', null].flatMap((chat_id) => [
    ['history', { chat_id }],
    ['recent', { chat_id }],
  ]),
  ...[
    null,
    true,
    1,
    '',
    ' \t',
    '  ',
    'x'.repeat(129),
    'x\n',
    'x\u0086',
    'x\u202e',
    'x\u200b',
    'x\ud800',
  ].flatMap((q) => [
    ['search', { query: q }],
    ['list', { match: q }],
  ]),
])
  error(await callInbox(op, args), 'invalid_or_disabled_operation')
await check(poll(inboxPollPacket(), owner, sending), 403)
assert.equal(mailbox(), undefined)
console.log('PASS six inbox tools, optional iMessage drafts and sends, one recent_messages with two views')

// Count jobs, not transport polls. A single inbox request must never enqueue
// a separate status preflight or a second lookup to widen a result window.
sql.exec(`CREATE TEMP TABLE job_count(n INTEGER);
  INSERT INTO job_count VALUES(0);
  CREATE TEMP TRIGGER count_job AFTER INSERT ON bridge_mailbox
  BEGIN UPDATE job_count SET n=n+1; END;`)
const jobCount = () => sql.prepare('SELECT n FROM job_count').get().n
async function inboxResponse(op, args, fields, settings = sending) {
  const before = jobCount()
  const base = isScoped(op, args) ? scopedDefaults : defaults[op]
  const expected = base ? { ...base, ...args } : { ...args }
  if (op === 'recent') delete expected.view
  asleep = async () => {
    const row = mailbox()
    assertPrivate()
    assert.equal(row.state, 'queued')
    assert.equal(row.deadline, time - 375 + 10000)
    const job = open('job', row.packet, key)
    assert.deepEqual(job, { ...who, op, args: expected, ticket: row.ticket, deadline: row.deadline })
    const proof = inboxPollPacket()
    const res = await poll(proof, undefined, settings)
    assert.equal(res.status, 200)
    assert.deepEqual(open('assignment', await res.text(), key), {
      ...who,
      challenge: open('poll', proof, key).challenge,
      packet: row.packet,
    })
    assert.equal(mailbox().state, 'claimed')
    await check(poll(proof, undefined, settings), 409)
    const packet = seal('result', { ...who, ticket: job.ticket, deadline: job.deadline, ...fields }, key)
    await check(request('/bridge/result', packet, undefined, settings), 204)
    assertPrivate()
  }
  const res = await callInbox(op, args, owner, settings)
  assert.equal(jobCount() - before, 1, op + ' must enqueue exactly one job')
  assert.equal(mailbox(), undefined)
  return res
}
const exampleRecipient = '+12025550123',
  exampleText = 'Fixture text\nCafé 🧑‍💻'
const prepared = {
  draft_id: randomUUID(),
  text: exampleText,
  recipients: [exampleRecipient],
  expires_at: time + 180000,
}
const proposal = { contact: 'Zoë', text: exampleText }
const submission = { draft_id: prepared.draft_id, recipients: prepared.recipients, text: exampleText }

// Even the correct viewer cannot start work via browser cross-site POSTs
// or calls with missing or malformed JSON-RPC request IDs.
for (const params of [
  { name: 'recent_messages', arguments: {} },
  { name: 'prepare_imessage', arguments: proposal },
  { name: 'send_imessage', arguments: submission },
]) {
  const body = (id) => JSON.stringify({ jsonrpc: '2.0', id, method: 'tools/call', params })
  const crossSite = new Request('https://fixture.invalid/mcp', {
    method: 'POST',
    body: body('request-1'),
    headers: { 'oai-authenticated-user-id': owner, 'sec-fetch-site': 'cross-site' },
  })
  await check(worker.fetch(crossSite, { ...env, ...sending }), 403)
  for (const id of [undefined, null, false, {}, [], 2 ** 53, 1.5]) {
    const response = await request('/mcp', body(id), owner, sending)
    assert.equal((await response.json()).error.code, -32600)
  }
}
for (const payload of ['{', 'x'.repeat(16385)]) {
  const response = await request('/mcp', payload, owner, sending)
  assert.equal((await response.json()).error.code, -32700)
}

for (const flag of [undefined, null, 1, true, 'yes', 'true', '0', ' 1']) {
  const restricted = { BRIDGE_ALLOW_SEND: flag }
  assert.deepEqual((await rpc('tools/list', {}, '', restricted)).tools, catalog.tools.filter((t) => !writes.has(t.name)))
  error(await call('prepare_imessage', proposal, owner, restricted), 'invalid_or_disabled_operation')
  error(await call('send_imessage', submission, owner, restricted), 'invalid_or_disabled_operation')
}
assert.equal(jobCount(), 0)
for (const viewer of ['', 'another-viewer']) {
  error(await callInbox('draft', proposal, viewer), 'owner_required')
  error(await callInbox('submit_draft', submission, viewer), 'owner_required')
}
const noNewJobs = jobCount()
for (const args of [
  {},
  { ...proposal, approved: true },
  { ...proposal, confirmation_name: 'Someone else' },
  { ...proposal, contact: 'Fixture\nPerson' },
  { ...proposal, contact: 'Fixture\u202ePerson' },
  { ...proposal, contact: exampleRecipient },
  { ...proposal, contact: 'address@example.invalid' },
  { ...proposal, chat_id: 5 },
  { ...proposal, recipient: exampleRecipient },
  { text: exampleText },
  { contact: 'Zoë', text: ' ' },
  { text: exampleText, recipient: '…0123' },
  { text: '\u200d', contact: 'Zoë' },
  { text: '\u0301', contact: 'Zoë' },
  { text: 'a\u202eb', contact: 'Zoë' },
  { text: 'x'.repeat(1501), recipient: exampleRecipient },
])
  error(await callInbox('draft', args), 'invalid_or_disabled_operation')
for (const args of [
  {},
  { ...submission, confirmed: true },
  { ...submission, confirmation_name: proposal.contact },
  { ...submission, reviewed: true },
  { ...submission, draft_id: 'bad' },
  { ...submission, recipients: [exampleRecipient, exampleRecipient] },
  { ...submission, recipients: ['…0123'] },
  { ...submission, recipients: [] },
  { ...submission, text: null },
  { ...submission, skip_review: true },
])
  error(await callInbox('submit_draft', args), 'invalid_or_disabled_operation')
assert.equal(jobCount(), noNewJobs)
for (const contact of [proposal.contact, 'Gar', '   Fixture Person  ', '李明', 'Jo-Anne D’Angelo']) {
  const confirmation_name = contact === 'Gar' ? 'Gáry Miller' : contact.trim() + ' Smith'
  const result = await inboxResponse('draft', { contact, text: exampleText }, { data: { ...prepared, confirmation_name } })
  const draft = success(result).data
  assert.deepEqual(draft, { ...prepared, confirmation_name })
  const { draft_id, recipients, text } = draft
  assert.deepEqual({ draft_id, recipients, text }, submission)
}
// An address, chat ID or group does not establish a verified contact name.
const email = 'zoe@example.invalid'
for (const [target, recipients] of [
  [{ recipient: exampleRecipient }, [exampleRecipient]],
  [{ recipient: email }, [email]],
  [{ chat_id: 7 }, [exampleRecipient]],
  [{ chat_id: 8 }, [exampleRecipient, email]],
]) {
  const data = { ...prepared, recipients }
  const draft = success(await inboxResponse('draft', { ...target, text: exampleText }, { data })).data
  assert.deepEqual(draft, data)
}
// Reject extra fields from the device, including guessed display labels.
for (const data of [
  { ...prepared, text: 'other' },
  { ...prepared, confirmation_name: 'Someone else' },
  { ...prepared, account: 'private' },
  { ...prepared, recipients: ['…1234'] },
  { ...prepared, recipients: [exampleRecipient, 'z@example.invalid'] },
])
  error(await inboxResponse('draft', proposal, { data }), 'messages_unavailable')
// Even while rolling out an updated Mac, never substitute the partial query for a name.
assert.deepEqual(success(await inboxResponse('draft', proposal, { data: prepared })).data, prepared)
const choosePerson = { resolution: 'ambiguous', candidates: choices, truncated: false }
const partialDraft = { contact: 'Fix', text: exampleText }
assert.deepEqual(success(await inboxResponse('draft', partialDraft, { data: choosePerson })).data, choosePerson)
for (const data of [
  { ...choosePerson, draft_id: prepared.draft_id }, { ...choosePerson, messages: [] },
  { ...choosePerson, candidates: [choices[0], choices[0]] },
  { ...choosePerson, candidates: [choices[0], { ...choices[1], peer: exampleRecipient }] },
]) error(await inboxResponse('draft', partialDraft, { data }), 'messages_unavailable')
for (const [reason, resolution] of [['ambiguous_recipient', 'ambiguous'], ['recipient_not_found', 'not_found']])
  assert.deepEqual(success(await inboxResponse('draft', proposal, { error: reason })).data,
    { resolution, candidates: [], truncated: false })
console.log('PASS names for resolved contacts only, exact recipient routing and intact group membership')
error(await inboxResponse('draft', proposal, { error: 'scope_disabled' }), 'scope_disabled')
error(await inboxResponse('submit_draft', submission, { error: 'scope_disabled' }), 'scope_disabled')
for (const status of ['submitted', 'blocked', 'uncertain'])
  assert.deepEqual(success(await inboxResponse('submit_draft', submission, { data: { status } })).data, {
    status,
  })
const uncertain = 'send_uncertain_do_not_retry_check_messages'
for (const status of ['delivered', 'sent', 'failed', 'unverified'])
  error(await inboxResponse('submit_draft', submission, { data: { status } }), uncertain)
error(
  await inboxResponse('submit_draft', submission, { data: { status: 'submitted', text: 'fixture' } }),
  uncertain,
)
error(await inboxResponse('submit_draft', submission, { error: 'draft_unavailable' }), 'draft_unavailable')
const countBeforeTimeout = jobCount()
error(await callInbox('submit_draft', submission), uncertain)
assert.equal(jobCount() - countBeforeTimeout, 1)
assert.equal(mailbox(), undefined)
const reviewFlags = { ...statusFlags, writes_enabled: true }
assert.deepEqual(success(await inboxResponse('status', {}, { data: reviewFlags })).data, reviewFlags)
error(
  await inboxResponse('status', {}, { data: { ...reviewFlags, reactions_enabled: true } }),
  'messages_unavailable',
)
asleep = async () => {
  const job = await claim()
  await check(submit(seal('result', answer(job, { data: reviewFlags }))), 204)
}
assert.deepEqual(success(await call('connection_status', {})).data, { ...reviewFlags, writes_enabled: false })
const denied = {
  ...reviewFlags,
  read_access: false,
  writes_enabled: false,
  diagnostic: 'database_access_denied',
}
assert.deepEqual(success(await inboxResponse('status', {}, { data: denied })).data, denied)
for (const data of [
  { ...denied, diagnostic: 'private' },
  { ...denied, read_access: true },
  { ...reviewFlags, send_policy: 'unsafe' },
  { ...reviewFlags, contacts_access: 'yes' },
])
  error(await inboxResponse('status', {}, { data }), 'messages_unavailable')
console.log(
  'PASS exact drafts, owner checks, strict recipient groups, no approval flags, no duplicate timeout attempts',
)

// Only the fictional configured code is routable. Tool discovery must not reveal it.
const code = '55501'
const smsSettings = { ...sending, BRIDGE_SMS_SHORT_CODE: code }
const smsProposal = { short_code: code, text: exampleText }
const smsSubmission = { ...smsProposal, draft_id: randomUUID() }
const smsPrepared = { ...smsSubmission, expires_at: time + 180000 }
const smsOperations = [
  ['sms_draft', smsProposal],
  ['submit_sms', smsSubmission],
]
const smsCatalog = await rpc('tools/list', {}, '', smsSettings, installed)
assert.deepEqual(smsCatalog.tools.filter(withoutSMS), catalog.tools)
assert.deepEqual(
  smsCatalog.tools.filter(withSMS).map((t) => t.name),
  Object.values(smsNames),
)
assert.ok(!JSON.stringify(smsCatalog).includes(code))
for (const t of smsCatalog.tools.filter(withSMS)) {
  if (t.name === 'check_sms_send') {
    assert.equal(t.annotations.readOnlyHint, true)
    assert.deepEqual(t.inputSchema.required, ['correlation_id'])
    assert.deepEqual(Object.keys(t.inputSchema.properties), ['correlation_id'])
    continue
  }
  const submits = t.name === 'send_sms'
  const expected = Object.keys(submits ? smsSubmission : smsProposal).sort()
  assert.deepEqual(Object.keys(t.inputSchema.properties).sort(), submits ? [...expected, 'watch_for_reply'] : expected)
  assert.deepEqual([...t.inputSchema.required].sort(), expected)
  assert.equal(t.inputSchema.additionalProperties, false)
  assert.equal(t.inputSchema.properties.short_code.type, 'string')
  assert.equal(t.inputSchema.properties.short_code.pattern, '^[0-9]{5}$')
  assert.deepEqual(
    t.annotations,
    catalog.tools.find((tool) => tool.name === (submits ? 'send_imessage' : 'prepare_imessage')).annotations,
  )
  for (const phrase of [
    'say SMS',
    'all five digits',
    'entire exact text verbatim',
    'explicit yes',
    'THIS SMS without review',
    'Never retry',
  ])
    assert.ok(t.description.includes(phrase))
}
const beforeSMS = jobCount()
const malformedCodes = [
  undefined,
  null,
  false,
  Number(code),
  [code],
  {},
  '',
  '5550',
  '555010',
  '0555A',
  '５５５０１',
  ' ' + code,
  code + '\n',
  '+' + code,
  code + ',55502',
]
for (const value of malformedCodes) {
  const config = { ...sending, BRIDGE_SMS_SHORT_CODE: value }
  assert.deepEqual(await rpc('tools/list', {}, '', config), catalog)
  for (const [op, args] of smsOperations)
    error(await callInbox(op, args, owner, config), 'invalid_or_disabled_operation')
}
for (const value of [undefined, 1, '0', 'true']) {
  const config = { ...smsSettings, BRIDGE_ALLOW_SEND: value }
  assert.deepEqual((await rpc('tools/list', {}, '', config)).tools, catalog.tools.filter((t) => !writes.has(t.name)))
  for (const [op, args] of smsOperations)
    error(await callInbox(op, args, owner, config), 'invalid_or_disabled_operation')
}
for (const [op, args] of smsOperations) {
  error(await call(op, args, owner, smsSettings), 'invalid_or_disabled_operation')
  for (const viewer of ['', 'another-viewer'])
    error(await callInbox(op, args, viewer, smsSettings), 'owner_required')
  for (const invalid of [
    {},
    proposal,
    submission,
    ...[...malformedCodes, '55502'].map((short_code) => ({ ...args, short_code })),
    ...[
      'contact',
      'recipient',
      'recipients',
      'chat_id',
      'label',
      'confirmation_name',
      'skip_review',
      'approved',
    ].map((field) => ({ ...args, [field]: true })),
    ...['', ' ', '\u200d', 'a\u202eb', 'x'.repeat(1501)].map((text) => ({ ...args, text })),
  ])
    error(await callInbox(op, invalid, owner, smsSettings), 'invalid_or_disabled_operation')
}
for (const [op, args] of [
  ['sms_draft', smsSubmission],
  ['submit_sms', smsProposal],
  ['submit_sms', { ...smsSubmission, draft_id: 'bad' }],
  ['draft', smsProposal],
  ['draft', { text: exampleText, recipient: code }],
  ['submit_draft', smsSubmission],
  ['submit_draft', { ...submission, recipients: [code] }],
  ['submit_draft', { ...submission, recipients: [exampleRecipient, code] }],
])
  error(await callInbox(op, args, owner, smsSettings), 'invalid_or_disabled_operation')
assert.equal(jobCount(), beforeSMS)

const smsDraft = (fields) => inboxResponse('sms_draft', smsProposal, fields, smsSettings)
// Async SMS must return before the device starts its next poll. Route the
// encrypted assignment and its eventual receipt through the real Worker.
async function submitReceipt(args, fields, settings) {
  const before = jobCount(), queued_at = time
  const { watch_for_reply, ...expected } = args
  const correlation_id = args.draft_id
  const queued = success(await callInbox('submit_sms', args, owner, settings))
  const base = { correlation_id, queued_at, expires_at: queued_at + 900000 }
  assert.deepEqual(queued, { source: 'SMS', data: { ...base, status: 'queued', check_with: 'check_sms_send',
    ...(watch_for_reply && { watch_status: 'awaiting_verification' }) } })
  assert.equal(time, queued_at)
  assert.equal(jobCount() - before, 1)
  assertPrivate()
  const row = mailbox()
  assert.equal(row.state, 'queued')
  const job = open('job', row.packet)
  assert.deepEqual(job, { ...who, op: 'submit_sms', args: expected, ticket: row.ticket, deadline: row.deadline })
  const read = async () => success(await callInbox('check_sms_send', { correlation_id }, owner, settings))
  assert.deepEqual(await read(), queued)
  time++
  const proof = inboxPollPacket()
  const response = await poll(proof, undefined, settings)
  assert.equal(response.status, 200)
  assert.deepEqual(open('assignment', await response.text()), {
    ...who, challenge: open('poll', proof).challenge, packet: row.packet,
  })
  assert.equal(mailbox().state, 'claimed')
  assert.equal(mailbox().packet, '')
  const packet = seal('result', answer(job, fields))
  await check(request('/bridge/result', packet, undefined, settings), 204)
  assert.equal(mailbox(), undefined)
  await check(request('/bridge/result', packet, undefined, settings), 409)
  const receipt = await read()
  assert.equal(receipt.source, 'SMS')
  assert.equal(jobCount() - before, 1)
  const { status, ...details } = receipt.data
  const metadata = { ...base, last_checked_at: time }
  for (const [field, value] of Object.entries(metadata)) {
    assert.equal(details[field], value)
    delete details[field]
  }
  return { status, ...details }
}
const smsSubmit = (fields) => submitReceipt({ ...smsSubmission, draft_id: randomUUID() }, fields, smsSettings)
assert.deepEqual(success(await smsDraft({ data: smsPrepared })), { source: 'SMS', data: smsPrepared })
for (const data of [
  prepared,
  { ...smsPrepared, short_code: '55502' },
  { ...smsPrepared, short_code: Number(code) },
  { ...smsPrepared, text: 'changed' },
  { ...smsPrepared, draft_id: 'invalid' },
  { ...smsPrepared, expires_at: null },
  { ...smsPrepared, recipients: [code] },
  { ...smsPrepared, confirmation_name: 'Fixture person' },
])
  error(await smsDraft({ data }), 'messages_unavailable')
for (const data of [smsPrepared, { ...prepared, recipients: [exampleRecipient, code] }])
  error(
    await inboxResponse('draft', { chat_id: 7, text: exampleText }, { data }, smsSettings),
    'messages_unavailable',
  )
for (const errorCode of [
  'scope_disabled',
  'invalid_arguments',
  'sms_route_unavailable',
  'draft_unavailable',
]) {
  error(await smsDraft({ error: errorCode }), errorCode)
  assert.deepEqual(await smsSubmit({ error: errorCode }), { status: 'blocked', reason: errorCode })
}
error(await smsDraft({ error: 'messages_automation_unavailable' }), 'messages_automation_unavailable')
error(
  await inboxResponse('draft', proposal, { error: 'sms_route_unavailable' }, smsSettings),
  'messages_unavailable',
)
async function checkSMSOutcomes(tools, submit) {
  const tool = tools.find((t) => t.name === 'send_sms')
  assert.match(tool.description, /queued/)
  assert.match(tool.description, /check_sms_send/)
  assert.match(tool.description, /Only sent means Messages marked this exact new SMS as sent/)
  assert.match(tool.description, /Never claim delivery/)
  assert.match(tool.description, /unverified, uncertain or timeout, say sending is unconfirmed/)
  const uncertain = { status: 'uncertain', check_with: 'check_sms_send' }
  const unverified = { status: 'unverified', check_with: 'check_sms_send' }
  for (const status of ['failed', 'blocked'])
    assert.deepEqual(await submit({ data: { status } }), { status })
  const sent = { status: 'sent', message_id: 99 }
  assert.deepEqual(await submit({ data: sent }), { ...sent, verified_at: time })
  for (const status of ['submitted', 'unverified'])
    assert.deepEqual(await submit({ data: { status } }), unverified)
  for (const status of ['sent', 'uncertain', 'delivered', 'Sent', 'pending', true, null, {}])
    assert.deepEqual(await submit({ data: { status } }), uncertain)
  for (const status of ['submitted', 'sent', 'failed'])
    assert.deepEqual(await submit({ data: { status, short_code: code } }), uncertain)
  assert.deepEqual(await submit({ error: 'private_error' }), uncertain)
}
await checkSMSOutcomes(smsCatalog.tools, smsSubmit)
console.log(
  'PASS opt-in SMS, one exact short code, separate routes, exact readback instructions and no retries',
)

// General SMS remains opt-in on upgrades. Its selectors are mutually exclusive,
// and a contact becomes one exact phone number before the reviewed submission.
const generalSMS = { ...sending, BRIDGE_ALLOW_SMS: '1' }
const phoneProposal = { recipient: exampleRecipient, text: exampleText }
const phoneSubmission = { ...phoneProposal, draft_id: randomUUID() }
const phonePrepared = { ...phoneSubmission, expires_at: time + 180000 }
const phoneOperations = [
  ['sms_draft', phoneProposal],
  ['sms_draft', proposal],
  ['submit_sms', phoneSubmission],
]
const generalCatalog = await rpc('tools/list', {}, '', generalSMS, installed)
assert.deepEqual(generalCatalog.tools.filter(withoutSMS), catalog.tools)
assert.deepEqual((await rpc('tools/list', {}, '', { ...generalSMS, BRIDGE_SMS_SHORT_CODE: 'off' }, installed)).tools, generalCatalog.tools)
assert.deepEqual((await rpc('tools/list', {}, '', { ...sending, BRIDGE_SMS_SHORT_CODE: 'off' }, installed)).tools, catalog.tools)
assert.deepEqual(generalCatalog.tools.filter(withSMS).map((t) => t.name), Object.values(smsNames))
for (const t of generalCatalog.tools.filter(withSMS)) {
  if (t.name === 'check_sms_send') {
    assert.equal(t.annotations.readOnlyHint, true)
    assert.deepEqual(t.inputSchema.required, ['correlation_id'])
    assert.deepEqual(Object.keys(t.inputSchema.properties), ['correlation_id'])
    continue
  }
  const submits = t.name === 'send_sms'
  const { properties, required, additionalProperties } = t.inputSchema
  assert.equal(additionalProperties, false)
  assert.deepEqual(Object.keys(properties).sort(), [
    ...(submits ? ['draft_id'] : ['chat_id','contact']),
    'recipient',
    'short_code',
    'text',
    ...(submits ? ['watch_for_reply'] : []),
  ])
  assert.deepEqual(required, submits ? ['draft_id', 'text'] : ['text'])
  assert.equal(properties.short_code.pattern, '^[0-9]{4,6}$')
  assert.equal(properties.recipient.pattern, '^\\+[1-9][0-9]{6,14}$')
  assert.deepEqual(t.annotations, smsCatalog.tools.find((s) => t.name === s.name).annotations)
  for (const phrase of [
    'exactly one of',
    'say SMS',
    'confirmation_name alone',
    'all digits of the short code',
    'entire exact text verbatim',
    'explicit yes',
    'THIS SMS without review',
    'Never retry a send or switch to iMessage',
  ])
    assert.ok(t.description.includes(phrase))
}
const beforeGeneral = jobCount()
for (const config of [
  ...[1, true, null, 'true', ' 1', '0', ''].map((BRIDGE_ALLOW_SMS) => ({ ...sending, BRIDGE_ALLOW_SMS })),
  ...[code, '', null, false].map((BRIDGE_SMS_SHORT_CODE) => ({ ...generalSMS, BRIDGE_SMS_SHORT_CODE })),
  { ...smsSettings, BRIDGE_ALLOW_SMS: '0' },
]) {
  assert.deepEqual(await rpc('tools/list', {}, '', config), catalog)
  for (const [op, args] of [...smsOperations, ...phoneOperations])
    error(await callInbox(op, args, owner, config), 'invalid_or_disabled_operation')
}
for (const [op, args] of phoneOperations) {
  for (const config of [smsSettings, sending, { BRIDGE_ALLOW_SMS: '1' }])
    error(await callInbox(op, args, owner, config), 'invalid_or_disabled_operation')
  for (const viewer of ['', 'another-viewer'])
    error(await callInbox(op, args, viewer, generalSMS), 'owner_required')
}
const invalidNumbers = [
  exampleRecipient.slice(1),
  exampleRecipient + '\n',
  '+' + code,
  '+01234567',
  '+123456',
  '+1234567890123456',
  '+1 202 555 0123',
  '+１２０２５５５０１２３',
  '…0123',
  email,
  [exampleRecipient],
  12345678,
  null,
]
for (const [op, fields] of [
  ['sms_draft', { text: exampleText }],
  ['submit_sms', { draft_id: phoneSubmission.draft_id, text: exampleText }],
]) {
  for (const target of [
    {},
    { recipient: exampleRecipient, short_code: code },
    { contact: proposal.contact, short_code: code },
    { recipient: exampleRecipient, contact: proposal.contact },
    { recipients: [exampleRecipient] },
    { chat_id: op === 'submit_sms' ? 7 : 0 },
    { chat_id: 7, recipient: exampleRecipient },
    { recipient: exampleRecipient, approved: true },
    { recipient: exampleRecipient, confirmation_name: proposal.contact },
    ...invalidNumbers.map((recipient) => ({ recipient })),
    ...['123', '1234567', '+1234', '123４', 12345, '1234\n', ' 1234'].map((short_code) => ({ short_code })),
    ...['A', 'A B', 'Fixture\u202ePerson', exampleRecipient, email, code].map((contact) => ({ contact })),
  ])
    error(await callInbox(op, { ...fields, ...target }, owner, generalSMS), 'invalid_or_disabled_operation')
}
error(
  await callInbox('submit_sms', { ...proposal, draft_id: phoneSubmission.draft_id }, owner, generalSMS),
  'invalid_or_disabled_operation',
)
assert.equal(jobCount(), beforeGeneral)

const generalDraft = (args, data) => inboxResponse('sms_draft', args, { data }, generalSMS)
for (const destination of [
  { short_code: '0123' },
  { short_code: '01234' },
  { short_code: '012345' },
  { recipient: '+1234567' },
  { recipient: '+123456789012345' },
  { recipient: exampleRecipient },
]) {
  const args = { ...destination, text: exampleText }
  const sendArgs = { ...args, draft_id: randomUUID() }
  const data = { ...sendArgs, expires_at: time + 180000 }
  assert.deepEqual(success(await generalDraft(args, data)), { source: 'SMS', data })
  assert.deepEqual(await submitReceipt(sendArgs, { data: { status: 'submitted' } }, generalSMS),
    { status: 'unverified', check_with: 'check_sms_send' })
}
for (const target of [{recipient:exampleRecipient},{short_code:'00123'}]) {
  const args = {chat_id:7,text:exampleText}
  const data = {...target,draft_id:randomUUID(),text:exampleText,expires_at:time+180000}
  assert.deepEqual(success(await generalDraft(args,data)).data,data)
  error(await callInbox('sms_draft',args,owner,smsSettings),'invalid_or_disabled_operation')
  for (const invalid of [{short_code:'123'}, {recipient:'…0123'}, {recipient:exampleRecipient,short_code:code},
    {confirmation_name:'Fixture'}, {chat_id:7}])
    error(await generalDraft(args,{draft_id:data.draft_id,text:data.text,expires_at:data.expires_at,...invalid}),
      'messages_unavailable')
}
for (const contact of ['  Zoë ', '李明', 'Jo-Anne D’Angelo']) {
  const confirmation_name = contact.trim() + ' Kim'
  const result = await generalDraft({ contact, text: exampleText }, { ...phonePrepared, confirmation_name })
  assert.deepEqual(success(result), {
    source: 'SMS',
    data: { ...phonePrepared, confirmation_name },
  })
}
for (const [reason, resolution] of [['ambiguous_recipient', 'ambiguous'], ['recipient_not_found', 'not_found']])
  assert.deepEqual(success(await inboxResponse('sms_draft', proposal, { error: reason }, generalSMS)).data,
    { resolution, candidates: [], truncated: false })
error(await inboxResponse('sms_draft', proposal, { error: 'sms_route_unavailable' }, generalSMS), 'sms_route_unavailable')
for (const args of [phoneProposal, proposal]) {
  for (const data of [
    prepared,
    smsPrepared,
    { ...phonePrepared, text: 'different' },
    { ...phonePrepared, confirmation_name: 'Another name' },
    { ...phonePrepared, short_code: code },
    ...invalidNumbers.map((recipient) => ({ ...phonePrepared, recipient })),
  ])
    error(await generalDraft(args, data), 'messages_unavailable')
}
error(await generalDraft(phoneProposal, { ...phonePrepared, recipient: '+12025550124' }), 'messages_unavailable')
error(await generalDraft(smsProposal, phonePrepared), 'messages_unavailable')
error(await generalDraft(smsProposal, { ...smsPrepared, short_code: '55502' }), 'messages_unavailable')
error(await inboxResponse('draft', proposal, { data: phonePrepared }, generalSMS), 'messages_unavailable')
await checkSMSOutcomes(generalCatalog.tools, (fields) =>
  submitReceipt({ ...phoneSubmission, draft_id: randomUUID() }, fields, generalSMS),
)
console.log('PASS SMS by name, exact number or short code, exclusive configuration and validated replies')

{
  const correlation_id = phoneSubmission.draft_id
  const query = { correlation_id }
  // Isolate the next verification from intentionally unresolved earlier fixtures.
  sql.exec('DELETE FROM sms_receipts')
  const send = (data) => submitReceipt({ ...phoneSubmission, watch_for_reply: true }, { data }, generalSMS)
  for (const watch_for_reply of [1, 'true', null])
    error(await callInbox('submit_sms', { ...phoneSubmission, watch_for_reply }, owner, generalSMS), 'invalid_or_disabled_operation')
  for (const args of [{}, { correlation_id: 'not-an-id' }, { ...query, text: exampleText }])
    error(await callInbox('check_sms_send', args, owner, generalSMS), 'invalid_or_disabled_operation')
  error(await callInbox('check_sms_send', query, 'wrong-owner', generalSMS), 'owner_required')
  error(await callInbox('check_sms_send', query, owner, sending), 'invalid_or_disabled_operation')
  // Devices with no server receipt still accept the read-only status check.
  const legacy = (data) => inboxResponse('check_sms_send', query, { data }, generalSMS)
  for (const data of [{ status: 'sent' }, { status: 'sent', message_id: -1 }, { status: 'unverified', message_id: 99 },
    { status: 'sent', message_id: 99, text: exampleText }, { status: 'delivered' }])
    error(await legacy(data), 'messages_unavailable')
  for (const status of ['unverified', 'unknown', 'failed'])
    assert.deepEqual(success(await legacy({ status })), { source: 'SMS', data: { status, correlation_id } })
  assert.deepEqual(await send({ status: 'unverified' }), {
    status: 'unverified', watch_status: 'awaiting_verification', check_with: 'check_sms_send',
  })
  const beforeCheck = jobCount()
  const receipt = async () => success(await callInbox('check_sms_send', query, owner, generalSMS)).data
  assert.equal((await receipt()).status, 'unverified')
  time += 1000
  const response = await poll(inboxPollPacket(), undefined, generalSMS)
  assert.equal(response.status, 200)
  const job = open('job', open('assignment', await response.text()).packet)
  assert.equal(job.op, 'check_sms_send')
  assert.deepEqual(job.args, query)
  assert.equal(mailbox(), undefined)
  const verify = (data) => request('/bridge/result', seal('result', answer(job, { data })), undefined, generalSMS)
  for (const data of [{ status: 'sent' }, { status: 'sent', message_id: -1 }, { status: 'unverified', message_id: 99 },
    { status: 'sent', message_id: 99, text: exampleText }, { status: 'delivered' }]) {
    await check(verify(data), 409)
    assert.equal((await receipt()).status, 'unverified')
  }
  await check(verify({ status: 'sent', message_id: 99 }), 204)
  const data = await receipt()
  assert.equal(data.status, 'sent')
  assert.equal(data.verified_at, time)
  assert.equal(jobCount(), beforeCheck)
  assert.equal(data.watch_status, 'pending')
  assert.equal(data.message_id, 99)
  assert.equal(data.correlation_id, correlation_id)
  assert.equal(data.watch_expires_at, time + 300000)
  const row = sql.prepare('SELECT * FROM bridge_watches WHERE id=?').get(data.watch_id)
  const pinned = open('watch', row.packet)
  assert.deepEqual(pinned.selector, { after_id: 99 })
  assert.equal(pinned.data.service, 'sms')
  assert.ok(!JSON.stringify(pinned).includes(exampleRecipient))
  assert.equal(success(await call('cancel_reply', { watch_id: data.watch_id })).data.status, 'cancelled')
  assert.equal((await receipt()).watch_status, 'cancelled')
  const duplicate = success(await callInbox('submit_sms', { ...phoneSubmission, watch_for_reply: true }, owner, generalSMS))
  assert.deepEqual(duplicate.data, await receipt())
  assert.equal(jobCount(), beforeCheck)
  console.log('PASS isolated SMS correlation, late confirmation and optional single-send watch')
}

// An unclaimed SMS expires without reaching the Mac. A retried tool call
// returns the original receipt. Only a read-only recheck can follow timeout.
for (const [submission, settings] of [[smsSubmission, smsSettings], [phoneSubmission, generalSMS]]) {
  const args = { ...submission, draft_id: randomUUID() }
  const correlation_id = args.draft_id
  const before = jobCount()
  const submitOnce = async () => success(await callInbox('submit_sms', args, owner, settings)).data
  const queued = await submitOnce()
  assert.equal(queued.status, 'queued')
  assert.deepEqual(await submitOnce(), queued)
  time = mailbox().deadline
  assert.deepEqual(await submitOnce(), { ...queued, status: 'uncertain' })
  const response = await poll(inboxPollPacket(), undefined, settings)
  assert.equal(response.status, 200)
  const job = open('job', open('assignment', await response.text()).packet)
  assert.equal(job.op, 'check_sms_send')
  assert.deepEqual(job.args, { correlation_id })
  assert.equal(mailbox(), undefined)
  await check(request('/bridge/result', seal('result', answer(job, { data: { status: 'failed' } })), undefined, settings), 204)
  const receipt = success(await callInbox('check_sms_send', { correlation_id }, owner, settings))
  assert.equal(receipt.data.status, 'failed')
  assert.deepEqual(await submitOnce(), receipt.data)
  assert.equal(jobCount(), before + 1)
}
console.log('PASS duplicate submissions reuse receipts before and after timeout with no send retry')

// Reads work with sending disabled. Explicit service selectors reach the
// device unchanged. Default iMessage jobs retain their original wire shape.
const smsRead = { service: 'sms' }
const smsThread = { ...smsRead, sms_address: '01234' }
const smsIncoming = { ...scopedRow, ...smsRead }
const smsOutgoing = { ...outgoingRow, ...smsRead, send_status: 'sent' }
const smsPreview = { ...preview, ...smsRead }
const smsReplyPreview = { ...group.preview, ...smsRead, send_status: 'delivered' }
const beforeReadErrors = jobCount()
for (const [op, args] of inboxCases) {
  for (const service of [null, '', 'SMS', 'rcs', 'imessage ', false, ['sms'], {}])
    error(await callInbox(op, { ...args, service }), 'invalid_or_disabled_operation')
  if (op !== 'recent')
    error(await callInbox(op, { ...args, ...smsThread }), 'invalid_or_disabled_operation')
}
for (const [op, args] of [['status', {}], ['draft', proposal], ['submit_draft', submission], ...smsOperations])
  error(await callInbox(op, { ...args, ...smsRead }, owner, generalSMS), 'invalid_or_disabled_operation')
for (const args of [
  { sms_address: code },
  { ...smsThread, service: 'imessage' },
  { ...smsThread, ...byName },
  { ...smsThread, chat_id: 7 },
  { ...smsThread, view: 'conversations' },
  ...[...invalidNumbers, '123', '1234567', '１２３４', '1234\n', ' 1234', 1234, ''].map(
    (sms_address) => ({ ...smsRead, sms_address }),
  ),
])
  error(await callInbox('recent', args), 'invalid_or_disabled_operation')
for (const viewer of ['', 'another-viewer']) error(await callInbox('recent', smsThread, viewer), 'owner_required')
assert.equal(jobCount(), beforeReadErrors)

for (const [op, args, data] of [
  ...inboxCases,
  ...inboxCases.slice(1).map(([op, args, data]) => [op, { ...args, service: 'imessage' }, data]),
  ['recent', smsRead, { messages: [smsIncoming], truncated: true }],
  ['recent', { ...smsRead, ...byName }, { messages: [smsIncoming, smsOutgoing], truncated: false }],
  ['recent', { ...smsRead, chat_id: 7 }, { messages: [smsIncoming, smsOutgoing], truncated: false }],
  ...['0123', '01234', '012345', exampleRecipient].map((sms_address) => [
    'recent',
    { ...smsRead, sms_address },
    { messages: [smsIncoming, smsOutgoing], truncated: false },
  ]),
  ['recent', { ...smsThread, direction: 'received', limit: 1 }, { messages: [smsIncoming], truncated: true }],
  ...['sent', 'delivered', 'unknown', undefined].map((send_status) => [
    'recent',
    { ...smsThread, view: 'messages', direction: 'sent', limit: 1 },
    { messages: [{ ...outgoingRow, ...smsRead, ...(send_status ? { send_status } : {}) }], truncated: false },
  ]),
  ...[smsThread, { ...smsRead, ...byName }].flatMap((args) =>
    [ambiguous, incomplete, missing].map((data) => ['recent', args, data]),
  ),
  ['unread', smsRead, { messages: [smsIncoming] }],
  ['list', { ...smsRead, match: 'Fi' }, { chats: [chat], truncated: false }],
  ['history', { ...smsRead, chat_id: 7 }, { messages: [smsIncoming, smsOutgoing] }],
  ['search', { ...smsRead, query: 'Fixture' }, { messages: [smsIncoming] }],
  [
    'conversations',
    smsRead,
    { chats: [{ ...direct, preview: smsPreview }, { ...group, preview: smsReplyPreview }], truncated: false },
  ],
  ['recent', undefined, { messages: [{ ...incomingRow, unread: false }], truncated: false }],
  ['recent', { view: 'messages' }, { messages: [incomingRow], truncated: true }],
  [
    'recent',
    { view: 'messages', direction: 'sent', limit: 1 },
    { messages: [outgoingRow], truncated: false },
  ],
  ['recent', byName, scopedPage],
  ...[byName, { chat_id: 7 }].map((args) => [
    'recent',
    args,
    { messages: [scopedRow, outgoingRow], truncated: true },
  ]),
  ['recent', { chat_id: 7, limit: 1, direction: 'received' }, scopedPage],
  [
    'recent',
    { view: 'messages', ...byName, direction: 'sent' },
    { messages: [outgoingRow], truncated: false },
  ],
  [
    'recent',
    { ...byName, direction: 'both', limit: 2 },
    { messages: [scopedRow, outgoingRow], truncated: true },
  ],
  [
    'recent',
    { view: 'messages', chat_id: 7, direction: 'both', limit: 2 },
    { messages: [scopedRow, outgoingRow], truncated: false },
  ],
  ['recent', { chat_id: Number.MAX_SAFE_INTEGER }, { messages: [], truncated: false }],
  ['recent', byName, ambiguous],
  ['recent', byName, missing],
  ['recent', byName, incomplete],
  [
    'recent',
    byName,
    { ...ambiguous, candidates: Array.from({ length: 10 }, (_, i) => ({ ...choices[0], id: i + 1 })) },
  ],
  ...['Al', 'Zoë Kim', '李明', 'Jo-Anne D’Angelo', "O'Brien Jr.", 'Jose\u0301', '𐐀'.repeat(128)].map(
    (contact) => ['recent', { contact }, missing],
  ),
  ['recent', { direction: 'received' }, { messages: [], truncated: false }],
  ['recent', { direction: 'sent' }, { messages: [outgoingRow], truncated: true }],
  ['recent', { limit: 2, direction: 'both' }, { messages: [incomingRow, outgoingRow], truncated: true }],
  [
    'recent',
    { limit: 20 },
    { messages: Array.from({ length: 20 }, (_, i) => ({ ...incomingRow, id: 101 - i })), truncated: false },
  ],
  ['conversations', undefined, { chats: [], truncated: false }],
  [
    'conversations',
    { limit: 1 },
    { chats: [{ id: 9, last_message_at: incoming.sent_at, preview }], truncated: true },
  ],
  ['conversations', { limit: 1 }, { chats: [group], truncated: true }],
  ['conversations', { direction: 'sent' }, { chats: [group], truncated: false }],
  [
    'conversations',
    { direction: 'received', limit: 2 },
    { chats: [direct, receivedGroup], truncated: false },
  ],
  [
    'conversations',
    { direction: 'both', limit: 20 },
    {
      chats: Array.from({ length: 20 }, (_, i) => ({
        ...group,
        id: 50 - i,
        preview: { ...group.preview, id: 99 - i },
      })),
      truncated: false,
    },
  ],
  ['history', { chat_id: 7, before_id: 1 }, { messages: [incomingRow] }],
  ['unread', {}, { messages: [] }],
  ['list', {}, { chats: [] }],
  ['search', { query: '🎈'.repeat(128) }, { messages: [] }],
]) {
  const expected =
    op === 'conversations'
      ? {
          messages: data.chats.map((chat) => {
            const row = { ...chat.preview, chat_id: chat.id, is_preview: true }
            if (chat.name !== undefined) row.chat_name = chat.name
            if (chat.peer !== undefined) row.peer = chat.peer
            if (chat.is_group !== undefined) row.is_group = chat.is_group
            return row
          }),
          truncated: data.truncated,
        }
      : isScoped(op, args)
        ? { ...data, messages: [...data.messages].reverse() }
        : data
  const sms = args?.service === 'sms'
  const result = await inboxResponse(op, args, { data }, sms ? {} : sending)
  assert.deepEqual(success(result), { source: sms ? 'SMS' : 'iMessage', data: expected })
}
for (const [op, args, fields] of [
  // Mismatched services, unsafe status claims, raw addresses and mixed
  // conversations invalidate the whole result, including nested previews.
  ...[{}, { service: 'imessage' }].flatMap((args) => [
    ['recent', args, { data: { messages: [smsIncoming], truncated: false } }],
    ['recent', { ...args, direction: 'sent' }, { data: { messages: [{ ...outgoingRow, send_status: 'sent' }], truncated: false } }],
    ['conversations', args, { data: { chats: [{ ...direct, preview: smsPreview }], truncated: false } }],
  ]),
  ...[
    [incomingRow],
    [smsIncoming, outgoingRow],
    [{ ...smsIncoming, service: 'imessage' }],
    [{ ...smsIncoming, service: 'SMS' }],
    [{ ...smsIncoming, send_status: 'sent' }],
    [{ ...smsIncoming, sender: '01234' }],
    [{ ...smsIncoming, peer: exampleRecipient }],
    [{ ...smsIncoming, chat_id: undefined }],
    [smsIncoming, { ...smsOutgoing, chat_id: 8 }],
    ...['read', 'submitted', 'failed', 'Sent', true, null, {}].map((send_status) => [
      { ...smsOutgoing, send_status },
    ]),
  ].map((messages) => ['recent', smsThread, { data: { messages, truncated: false } }]),
  ['recent', smsThread, { data: { ...ambiguous, candidates: [{ ...choices[0], ...smsRead }, choices[1]] } }],
  ['list', smsRead, { data: { chats: [{ ...chat, ...smsRead }] } }],
  ['search', { ...smsRead, query: 'Fixture' }, { data: { messages: [incomingRow] } }],
  ['history', { ...smsRead, chat_id: 7 }, { data: { messages: [outgoingRow] } }],
  ['unread', smsRead, { data: { messages: [incomingRow] } }],
  ...[
    direct,
    { ...direct, ...smsRead, preview: smsPreview },
    { ...direct, preview: { ...smsPreview, send_status: 'sent' } },
    { ...group, preview: { ...smsReplyPreview, service: 'imessage' } },
    { ...group, preview: { ...smsReplyPreview, send_status: 'submitted' } },
  ].map((row) => ['conversations', smsRead, { data: { chats: [row], truncated: false } }]),
  ['status', {}, { data: { ...statusFlags, text: 'Fixture text' } }],
  ['recent', {}, { data: { chats: [] } }],
  ['recent', {}, { error: 'private_error' }],
  ['recent', {}, { data: { messages: [] }, extra: true }],
  ['recent', {}, { data: { messages: [], truncated: 1 } }],
  ['recent', {}, { data: { messages: [], handle: 'fixture@example.invalid' } }],
  ['recent', {}, { data: { messages: [incomingRow] } }],
  ['recent', {}, { data: { messages: [incomingRow, { ...incomingRow, id: 100 }], truncated: false } }],
  [
    'recent',
    { limit: 1, direction: 'both' },
    { data: { messages: [incomingRow, outgoingRow], truncated: false } },
  ],
  ['recent', {}, { data: { messages: [outgoingRow], truncated: true } }],
  ['recent', { direction: 'sent' }, { data: { messages: [incomingRow], truncated: false } }],
  [
    'recent',
    { limit: 2, direction: 'received' },
    { data: { messages: [incomingRow, outgoingRow], truncated: false } },
  ],
  ['recent', { view: 'messages' }, { data: { chats: [direct], truncated: true } }],
  ['recent', {}, { data: { messages: [{ ...incomingRow, is_preview: true }], truncated: true } }],
  ['recent', { chat_id: 8 }, { data: scopedPage }],
  ...[byName, { chat_id: 7 }].flatMap((args) => [
    ['recent', args, { data: { messages: [{ ...scopedRow, chat_id: undefined }], truncated: false } }],
    [
      'recent',
      { ...args, limit: 2 },
      { data: { messages: [scopedRow, { ...scopedRow, id: 99, chat_id: 8 }], truncated: false } },
    ],
    ['recent', { ...args, direction: 'received' }, { data: { messages: [outgoingRow], truncated: false } }],
    ['recent', { ...args, direction: 'sent' }, { data: scopedPage }],
    [
      'recent',
      args,
      {
        data: {
          messages: Array.from({ length: 6 }, (_, i) => ({ ...scopedRow, id: 101 - i })),
          truncated: false,
        },
      },
    ],
  ]),
  // Resolution is only allowed for a contact query. No text or unused
  // identifiers may escape before the user chooses the desired thread.
  ['recent', {}, { data: ambiguous }],
  ['recent', { chat_id: 7 }, { data: missing }],
  ['conversations', {}, { data: ambiguous }],
  ['history', { chat_id: 7 }, { data: ambiguous }],
  ...[
    { ...ambiguous, messages: [scopedRow] },
    { ...ambiguous, text: 'Fixture text' },
    { ...ambiguous, resolution: 'other' },
    { ...ambiguous, resolution: undefined },
    { ...ambiguous, truncated: true },
    { ...incomplete, truncated: false },
    { ...missing, truncated: true },
    { ...missing, candidates: choices },
    { ...incomplete, candidates: choices },
    { ...missing, candidates: undefined },
    { ...missing, messages: undefined },
    { ...missing, truncated: undefined },
    { ...missing, messages: null },
    ...[
      null,
      {},
      [],
      choices.slice(0, 1),
      [choices[0], { ...choices[1], id: 7 }],
      Array.from({ length: 11 }, (_, i) => ({ ...choices[0], id: i + 1 })),
      ...[
        null,
        {},
        ...[
          { id: 0 },
          { id: 2 ** 53 },
          { id: true },
          { name: undefined },
          { name: 'fixture@example.invalid' },
          { peer: undefined },
          { peer: '+12025550123' },
          { peer: '…123' },
          { text: 'Fixture text' },
          { preview },
        ].map((part) => ({ ...choices[0], ...part })),
      ].map((row) => [row, choices[1]]),
    ].map((candidates) => ({ ...ambiguous, candidates })),
  ].map((data) => ['recent', byName, { data }]),
  ['history', { chat_id: 6 }, { data: { messages: [incomingRow] } }],
  ['history', { chat_id: 7, before_id: 101 }, { data: { messages: [incomingRow] } }],
  ['unread', {}, { data: { messages: [outgoingRow] } }],
  ['unread', {}, { data: { messages: [{ ...incomingRow, unread: false }] } }],
  [
    'recent',
    { direction: 'sent' },
    { data: { messages: [{ ...outgoingRow, sender_name: 'Fixture person' }], truncated: false } },
  ],
  ['list', {}, { data: { chats: [direct] } }],
  ['conversations', {}, { data: { messages: [incomingRow], truncated: false } }],
  ['conversations', {}, { data: { chats: [direct] } }],
  ['conversations', { direction: 'sent' }, { data: { chats: [direct], truncated: false } }],
  ['conversations', { direction: 'received' }, { data: { chats: [direct, group], truncated: true } }],
  ['conversations', { limit: 1 }, { data: { chats: [direct, group], truncated: true } }],
  ['conversations', {}, { data: { chats: [direct, { ...group, id: direct.id }], truncated: false } }],
  ['conversations', {}, { data: { chats: [direct, { ...direct, id: 8 }], truncated: false } }],
  [
    'conversations',
    {},
    {
      data: {
        chats: Array.from({ length: 6 }, (_, i) => ({
          ...group,
          id: 50 - i,
          preview: { ...group.preview, id: 99 - i },
        })),
        truncated: true,
      },
    },
  ],
  ...[
    null,
    {},
    chat,
    { ...direct, preview: null },
    { ...direct, preview: {} },
    { ...direct, peer: '+12025550123' },
    { ...direct, handle: 'private' },
    { ...direct, last_message_at: outgoing.sent_at },
    { ...group, peer: '…0123' },
    { ...group, unread: true },
    { ...group, preview: { ...group.preview, unread: false } },
    { ...group, preview: { ...group.preview, sender: '…1234' } },
    { ...group, preview: { ...group.preview, sender_name: 'Fixture person' } },
    { ...group, preview: { ...group.preview, text: '🎈'.repeat(241) } },
    ...[
      { id: 0 },
      { id: undefined },
      { from_me: 1 },
      { sent_at: undefined },
      { text: '' },
      { text: undefined },
      { sender: '+12025550123' },
      { sender_name: 'fixture@example.invalid' },
      { peer: '…0123' },
      { chat_id: 7 },
      { handle: 'private' },
      { unread: 0 },
    ].map((part) => ({ ...direct, preview: { ...preview, ...part } })),
  ].map((row) => ['conversations', {}, { data: { chats: [row], truncated: false } }]),
  ...[
    null,
    {},
    { ...chat, peer: 'fixture@example.invalid' },
    { ...chat, name: '12345' },
    { ...chat, is_group: 1 },
    { ...chat, id: 0 },
    { ...chat, last_message_at: '2026-03-30' },
    { ...chat, unread: 0 },
    { ...chat, members: [] },
  ].map((row) => ['list', {}, { data: { chats: [row] } }]),
  ...[
    {},
    null,
    ...[
      { id: 0 },
      { id: 2 ** 53 },
      { id: '1' },
      { chat_id: true },
      { unread: 0 },
      { chat_name: '\n' },
      { sender_name: '\u2066' },
      { from_me: 1 },
      { sent_at: '2026-02-29T01:00:00Z' },
      { text: '' },
      { text: 'a'.repeat(1502) },
      { text: '\u202e' },
      { sender: '1234' },
      { sender: '…12345' },
      { sender: 'fixture@example.invalid' },
      { peer: '+12025550123' },
      { sender_name: 'fixture@example.invalid' },
      { sender_name: 'x'.repeat(129) },
      { handle: 'private' },
    ].map((part) => ({ ...incomingRow, ...part })),
  ].map((row) => ['recent', {}, { data: { messages: [row], truncated: false } }]),
])
  error(await inboxResponse(op, args, fields), 'messages_unavailable')
for (const code of ['invalid_arguments', 'read_failed'])
  error(await inboxResponse('search', { query: 'x' }, { error: code }), code)

console.log(
  'PASS one job per lookup, contact and chat scopes, safe disambiguation, distinct chat previews and masked identities',
)
console.log('PASS SMS reads, address scope, outgoing status and service separation across all views')

// The fake clock lets the device wait for work without a real connection.
const countPoll = {
  reads: 0,
  writes: 0,
  prepare(query) {
    if (query.includes('_poll_guard')) {
      if (query.startsWith('SELECT')) this.reads++
      else this.writes++
    }
    return DB.prepare(query)
  },
}
time++
const idle = time
await check(poll(inboxPollPacket(), undefined, { ...sending, DB: countPoll }), 204)
assert.equal(countPoll.reads, 12)
assert.equal(countPoll.writes, 1)
assert.ok(time - idle >= 16500 && time - idle <= 18000)
const queueInbox = (op = 'recent', args = defaults.recent) => {
  const job = { ...who, ticket: randomUUID(), deadline: time + 10000, op, args }
  const packet = seal('job', job, key)
  sql
    .prepare("INSERT INTO bridge_mailbox(slot,ticket,deadline,state,packet) VALUES(1,?,?,'queued',?)")
    .run(job.ticket, job.deadline, packet)
  return packet
}
const clearQueue = () => sql.exec('DELETE FROM bridge_mailbox')
for (const [op, args] of [
  ['recent', { ...defaults.recent, service: 'rcs' }],
  ['recent', { ...defaults.recent, sms_address: '01234' }],
  ['recent', { ...defaults.recent, ...smsThread, ...byName }],
  ['recent', { ...defaults.recent, ...smsThread, chat_id: 7 }],
  ['conversations', { ...defaults.conversations, ...smsThread }],
  ['unread', smsThread],
]) {
  time++
  queueInbox(op, args)
  await check(poll(inboxPollPacket()), 403)
  assert.equal(mailbox().state, 'queued')
  clearQueue()
}
// A pending write from an earlier configuration can never be claimed after opt-out.
for (const [op, args] of [['draft', proposal], ['submit_draft', submission], ...smsOperations]) {
  time++
  queueInbox(op, args)
  await check(poll(inboxPollPacket()), 403)
  assert.equal(mailbox().state, 'queued')
  clearQueue()
}
// Revalidate the code at claim time, including rotation and queued invalid jobs.
for (const [op, args] of phoneOperations) {
  for (const config of [sending, smsSettings, { ...generalSMS, BRIDGE_SMS_SHORT_CODE: code }]) {
    time++
    queueInbox(op, args)
    await check(poll(inboxPollPacket(), undefined, config), 403)
    assert.equal(mailbox().state, 'queued')
    clearQueue()
  }
}
for (const [op, args] of smsOperations) {
  for (const [config, queuedArgs] of [
    [generalSMS, { ...args, recipient: exampleRecipient }],
    [sending, args],
    [{ ...smsSettings, BRIDGE_ALLOW_SEND: '0' }, args],
    [{ ...smsSettings, BRIDGE_SMS_SHORT_CODE: '55502' }, args],
    [smsSettings, { ...args, short_code: '55502' }],
    [smsSettings, { ...args, chat_id: 7 }],
    [smsSettings, { ...args, recipients: [code] }],
  ]) {
    time++
    queueInbox(op, queuedArgs)
    await check(poll(inboxPollPacket(), undefined, config), 403)
    assert.equal(mailbox().state, 'queued')
    clearQueue()
  }
}
time++
let queued
asleep = async () => {
  queued = queueInbox()
}
const delayed = await poll(inboxPollPacket(), undefined, sending)
assert.equal(delayed.status, 200)
assert.equal(open('assignment', await delayed.text(), key).packet, queued)
assert.equal(mailbox().state, 'claimed')
clearQueue()
for (const reason of [
  'cancel',
  'superseded',
  'stale',
  'bad_op',
  'bad_args',
  'bad_direction',
  'bad_view',
  'bad_contact',
  'bad_scope',
  'bad_group_contact',
  'bad_group_chat',
]) {
  time++
  const controller = new AbortController()
  asleep = async () => {
    if (reason === 'cancel') controller.abort()
    if (reason === 'stale') time += 18001
    if (reason === 'superseded') sql.prepare('UPDATE bridge_poll_guard SET seen=? WHERE slot=1').run(time)
    if (reason === 'bad_direction') queueInbox('conversations', { limit: 5, direction: 'all' })
    else if (reason === 'bad_view') queueInbox('recent', { ...defaults.recent, view: 'messages' })
    else if (reason === 'bad_contact')
      queueInbox('recent', { ...defaults.recent, contact: 'fixture@example.invalid' })
    else if (reason === 'bad_scope') queueInbox('recent', { ...defaults.recent, ...byName, chat_id: 7 })
    else if (reason === 'bad_group_contact')
      queueInbox('conversations', { ...defaults.conversations, ...byName })
    else if (reason === 'bad_group_chat')
      queueInbox('conversations', { ...defaults.conversations, chat_id: 7 })
    else if (reason === 'bad_op') queueInbox('contacts', {})
    else if (reason === 'bad_args') queueInbox('recent', { direction: 'received', limit: 0 })
    else queueInbox()
  }
  await check(
    request('/bridge/poll', inboxPollPacket(), '', sending, worker, controller.signal),
    reason.startsWith('bad_') ? 403 : 204,
  )
  assert.equal(mailbox().state, 'queued')
  clearQueue()
}
// A newer poll can arrive while the previous one is sealing its assignment.
time++
queueInbox()
const raceDB = {
  prepare(query) {
    if (query.startsWith('UPDATE bridge_mailbox'))
      sql.prepare('UPDATE bridge_poll_guard SET seen=? WHERE slot=1').run(++time)
    return DB.prepare(query)
  },
}
await check(poll(inboxPollPacket(), undefined, { ...sending, DB: raceDB }), 204)
assert.equal(mailbox().state, 'queued')
clearQueue()
const offline = time
error(await call('recent_messages', {}, owner, sending), 'messages_offline_or_timed_out')
assert.equal(time - offline, 10000)
assert.equal(mailbox(), undefined)
console.log(
  'PASS bounded long poll, delayed job, cancellation, stale and concurrent poll rejection, ten-second timeout',
)

// A simulated app sees only authenticated file bytes and an exact selector.
// The temporary download URL and the ChatGPT file ID stay at the relay.
const medium = 'imessage'
const fileText = Buffer.from('Attachment example 🌳\n')
const fileArgs = {
  service: medium, contact: 'Alex', file_name: 'Notes.txt', data_base64: fileText.toString('base64'),
}
const fileHash = async (data) => Buffer.from(await crypto.subtle.digest('SHA-256', data)).toString('hex')
const pending = {
  service: medium, draft_id: randomUUID(), file_name: fileArgs.file_name,
  size: fileText.length, sha256: await fileHash(fileText), recipients: [exampleRecipient],
}
const checked = { message_id: 117, attachment_id: 6 }
const selector = { service: medium, ...checked }
const linkedFile = { name: fileArgs.file_name, size: fileText.length, mime_type: 'text/plain' }
const part = { ...linkedFile, offset: 0, data_base64: fileArgs.data_base64 }

function fileAnswer(op, respond, settings = sending) {
  asleep = async () => {
    const row = mailbox()
    assertPrivate()
    assert.ok(!row.packet.includes('download_url') && !row.packet.includes(fileArgs.data_base64))
    const proof = inboxPollPacket()
    const res = await poll(proof, undefined, settings)
    assert.equal(res.status, 200)
    const envelope = await res.text()
    assert.ok(envelope.length <= 2150000 && row.packet.length <= 1600000)
    const assignment = open('assignment', envelope)
    assert.equal(assignment.challenge, open('poll', proof).challenge)
    assert.equal(assignment.packet, row.packet)
    const job = open('job', assignment.packet)
    assert.equal(job.op, op)
    assert.equal(mailbox().state, 'claimed')
    const reply = await respond(job.args)
    await check(submit(seal('result', answer(job, reply))), 204)
  }
}
const recentAttachment = async (attachments) =>
  inboxResponse('recent', {}, { data: { messages: [{ ...incomingRow, attachments }], truncated: false } })
const metadata = { ...linkedFile, id: checked.attachment_id }
assert.deepEqual(success(await recentAttachment([metadata])).data.messages[0].attachments, [metadata])
for (const invalid of [[], [metadata, metadata], [{ ...metadata, path: 'unsafe' }],
    [{ ...metadata, name: '../file.txt' }], [{ ...metadata, mime_type: 'bad type' }]])
  error(await recentAttachment(invalid), 'messages_unavailable')
const withPreview = { ...direct, preview: { ...preview, attachments: [metadata], attachments_truncated: true } }
const previewFiles = await inboxResponse('conversations', {}, { data: { chats: [withPreview], truncated: false } })
assert.deepEqual(success(previewFiles).data.messages[0].attachments, [metadata])

const beforeFiles = jobCount()
for (const op of ['prepare_attachment', 'send_attachment', 'read_attachment'])
  error(await call(op, {}, 'another-viewer', generalSMS), 'owner_required')
for (const params of [
  { ...fileArgs, recipient: exampleRecipient }, { ...fileArgs, service: undefined },
  { ...fileArgs, data_base64: 'oops!!!' }, { ...fileArgs, file_name: '../notes.txt' },
  { ...fileArgs, file_name: 'notes.command' }, { ...fileArgs, file_name: 'notes\u202e.txt' },
  { ...fileArgs, service: 'sms', file_name: 'notes.jpg' }, { ...fileArgs, text: 'caption' },
  { ...fileArgs, file: { download_url: 'https://files.oaiusercontent.com/file', file_id: 'file' } },
]) error(await call('prepare_attachment', params, owner, sending))
for (const params of [{ ...pending, skip_review: true }, { ...pending, sha256: 'bad' },
    { ...pending, size: 0 }, { ...pending, recipients: ['…0123'] }, { ...pending, service: 'sms' }])
  error(await call('send_attachment', params, owner, generalSMS), 'invalid_or_disabled_operation')
for (const params of [{ ...selector, offset: 0 }, { ...selector, service: 'any' }, { ...selector, message_id: 0 }])
  error(await call('read_attachment', params), 'invalid_or_disabled_operation')
error(await call('send_attachment', pending), 'invalid_or_disabled_operation')
error(await call('prepare_attachment', fileArgs), 'invalid_or_disabled_operation')
assert.equal(jobCount(), beforeFiles)

fileAnswer('file_draft', (args) => {
  assert.deepEqual(args, { ...fileArgs, size: fileText.length, sha256: pending.sha256, offset: 0, upload_id: args.upload_id })
  return { data: { ...pending, confirmation_name: 'Alex Smith', expires_at: time + 180000 } }
})
const staged = success(await call('prepare_attachment', fileArgs, owner, sending)).data
assert.deepEqual(staged, { ...pending, confirmation_name: 'Alex Smith', expires_at: time + 180000 })
fileAnswer('file_draft', () => ({ data: choosePerson }))
assert.deepEqual(success(await call('prepare_attachment', { ...fileArgs, contact: 'Fix' }, owner, sending)).data, choosePerson)
for (const tampered of [{ ...pending, size: 55 }, { ...pending, sha256: '0'.repeat(64) }, { ...pending, path: 'unsafe' }]) {
  fileAnswer('file_draft', () => ({ data: { ...tampered, expires_at: time + 180000 } }))
  error(await call('prepare_attachment', fileArgs, owner, sending), 'attachment_unavailable')
}
const sentFile = { status: 'sent', ...checked }
assert.deepEqual(success(await inboxResponse('submit_file', pending, { data: sentFile })).data, sentFile)
for (const data of [{ status: 'sent' }, { ...sentFile, path: 'unsafe' }, { status: 'submitted' }])
  error(await inboxResponse('submit_file', pending, { data }), uncertain)
const beforeTimeout = jobCount()
error(await call('send_attachment', pending, owner, sending), uncertain)
assert.equal(jobCount(), beforeTimeout + 1)
fileAnswer('attachment_chunk', (args) => {
  assert.deepEqual(args, { ...selector, offset: 0 })
  return { data: part }
})
const opened = await call('read_attachment', selector)
assert.equal(opened.structuredContent.data.name, part.name)
assert.equal(opened.structuredContent.data.untrusted_attachment, true)
assert.equal(opened.structuredContent.data.data_base64, undefined)
assert.deepEqual(opened.content[0], { type: 'text', text: fileText.toString() })
for (const invalid of [{ ...part, size: 1 }, { ...part, offset: 2 }, { ...part, name: '/path' }, { ...part, id: 1 }]) {
  fileAnswer('attachment_chunk', () => ({ data: invalid }))
  error(await call('read_attachment', selector), 'attachment_unavailable')
}

const chunkBytes = 786432
const multi = Buffer.alloc(chunkBytes + 12, 255)
const originalFetch = globalThis.fetch
const file = {
  file_id: 'file_example', file_name: 'Picture.jpg', mime_type: 'image/jpeg',
  download_url: 'https://files.oaiusercontent.com/example',
}
let downloads = 0
try {
  globalThis.fetch = async (url, options) => {
    downloads++
    assert.equal(url.href, file.download_url)
    assert.equal(options.redirect, 'error')
    assert.equal(options.credentials, 'omit')
    assert.ok(!options.headers)
    return new Response(multi)
  }
  const route = { service: 'sms', recipient: exampleRecipient }
  for (const download_url of ['file:///tmp/data', 'http://files.oaiusercontent.com/file',
      'https://files.oaiusercontent.com.example.invalid/file', 'https://user@files.oaiusercontent.com/file',
      'https://127.0.0.1/file']) {
    error(await call('prepare_attachment', { ...route, file: { ...file, download_url } }, owner, generalSMS))
  }
  error(await call('prepare_attachment', { ...route, file }, owner, smsSettings))
  assert.equal(downloads, 0)
  const largeDraft = { ...pending, service: route.service, size: multi.length, file_name: file.file_name, sha256: await fileHash(multi) }
  const largeResult = { ...largeDraft, expires_at: time + 180750 }
  fileAnswer('file_draft', (args) => {
    const common = {
      ...route, file_name: file.file_name, size: multi.length, upload_id: args.upload_id, sha256: largeDraft.sha256,
    }
    assert.deepEqual(args, { ...common, offset: 0, data_base64: multi.subarray(0, chunkBytes).toString('base64') })
    fileAnswer('file_draft', (last) => {
      assert.deepEqual(last, { ...common, offset: chunkBytes, data_base64: multi.subarray(chunkBytes).toString('base64') })
      return { data: largeResult }
    }, generalSMS)
    return { data: { next_offset: chunkBytes } }
  }, generalSMS)
  assert.deepEqual(success(await call('prepare_attachment', { ...route, file }, owner, generalSMS)).data, largeResult)
  assert.equal(downloads, 1)
  assert.deepEqual(success(await inboxResponse('submit_file', largeDraft, { data: sentFile }, generalSMS)).data, sentFile)
  const largeSelector = { ...checked, service: route.service }
  const serve = (offset) => fileAnswer('attachment_chunk', (args) => {
    assert.deepEqual(args, { ...largeSelector, offset })
    if (!offset) serve(chunkBytes)
    return { data: {
      name: file.file_name, mime_type: file.mime_type, size: multi.length, offset,
      data_base64: multi.subarray(offset, offset + chunkBytes).toString('base64'),
    } }
  })
  serve(0)
  const image = await call('read_attachment', largeSelector)
  assert.deepEqual(image.content[0], { type: 'image', mimeType: file.mime_type, data: multi.toString('base64') })
} finally {
  globalThis.fetch = originalFetch
}
assert.equal(mailbox(), undefined)
console.log('PASS scoped attachments, encrypted multi-part transfer, verified file send, no URL or path leakage')

{
  // Start and check watches without sleeping or occupying the normal mailbox.
  // Only idle authenticated device polls receive these read-only snapshots.
  const wait = (args, viewer = owner) => call('await_reply', args, viewer)
  const start = async (args) => success(await wait(args)).data
  const statusOf = async (watch_id) => success(await call('check_reply', { watch_id })).data
  const stop = async (watch_id) => success(await call('cancel_reply', { watch_id })).data
  const watchRow = (id) => sql.prepare('SELECT * FROM bridge_watches WHERE id=?').get(id)
  const anchor = { after_id: 99 }
  const replyPage = { messages: [incomingRow], anchor_id: 99, truncated: false }
  const noReply = { messages: [], anchor_id: 99, truncated: false }
  const carrierReply = { ...replyPage, messages: [{ ...incomingRow, service: 'sms' }] }
  const beforeWait = jobCount()
  const watchStart = time
  async function snapshot(expected) {
    time++
    assert.equal(mailbox(), undefined)
    const proof = challenge()
    const response = await poll(seal('poll', proof))
    assert.equal(response.status, 200)
    const assigned = open('assignment', await response.text())
    assert.equal(assigned.challenge, proof.challenge)
    const job = open('job', assigned.packet)
    assert.equal(job.op, 'await_reply')
    assert.deepEqual(job.args, { service: 'imessage', wait_ms: 0, ...expected })
    assert.equal(mailbox(), undefined)
    return (fields, status = 204) => check(submit(seal('result', answer(job, fields))), status)
  }
  for (const bad of [
    {}, { service: 'sms' }, { after_id: -1 }, { ...anchor, service: 'rcs' }, { chat_id: 1.5 },
    { ...anchor, wait_ms: 5 }, { ...anchor, text: 'not a send' }, { ...anchor, watch_id: randomUUID() },
    ...[0, 901, 4.5, '5', false].map((timeout_seconds) => ({ ...anchor, timeout_seconds })),
  ]) error(await wait(bad), 'invalid_or_disabled_operation')
  error(await wait(anchor, 'another-viewer'), 'owner_required')
  for (const name of ['check_reply', 'cancel_reply']) {
    error(await call(name, { watch_id: 'unknown' }), 'invalid_or_disabled_operation')
    error(await call(name, { watch_id: randomUUID() }), 'watch_not_found')
    error(await call(name, { watch_id: randomUUID() }, 'another-viewer'), 'owner_required')
  }
  const firstWatch = await start({ chat_id: 7, service: 'sms' })
  assert.equal(firstWatch.status, 'pending')
  assert.equal(firstWatch.expires_at, time + 300000)
  assert.deepEqual(await statusOf(firstWatch.watch_id), firstWatch)
  const statusArgs = { watch_id: firstWatch.watch_id, status_only: true }
  error(await call('check_reply', { ...statusArgs, status_only: 'true' }), 'invalid_or_disabled_operation')
  error(await call('cancel_reply', statusArgs), 'invalid_or_disabled_operation')
  assert.deepEqual(success(await call('check_reply', statusArgs)).data, { status: 'pending', last_registration: 'not_observed' })
  assert.equal(jobCount(), beforeWait)
  assert.equal(time, watchStart)
  assert.equal(mailbox(), undefined)
  const unchecked = watchRow(firstWatch.watch_id)
  assert.deepEqual(open('watch', unchecked.packet).selector, { chat_id: 7 })
  for (const field of [owner, device, '"sms"', 'chat_id', 'after_id'])
    assert.ok(!JSON.stringify(unchecked).includes(field))
  const firstSnapshot = await snapshot({ chat_id: 7, service: 'sms' })
  await firstSnapshot({ data: noReply })
  await firstSnapshot({ data: noReply }, 409)
  assert.equal((await statusOf(firstWatch.watch_id)).anchor_id, 99)
  time += 1000
  // A foreground call always wins while watches are due.
  const foreground = success(await inboxResponse('recent', {}, {
    data: { messages: [incomingRow], truncated: false },
  }))
  assert.deepEqual(foreground.data.messages, [incomingRow])
  const nextSnapshot = await snapshot({ ...anchor, service: 'sms', chat_id: 7 })
  await nextSnapshot({ data: carrierReply })
  const received = success(await call('check_reply', { watch_id: firstWatch.watch_id }))
  assert.deepEqual(success(await call('check_reply', statusArgs)).data, { status: 'received', last_registration: 'not_observed' })
  assert.equal(received.source, 'SMS')
  assert.equal(received.data.status, 'received')
  assert.deepEqual(received.data.messages, carrierReply.messages)
  assert.ok(!JSON.stringify(watchRow(firstWatch.watch_id)).includes('Fixture text'))
  assert.ok(watchRow(firstWatch.watch_id).due > time)
  time += 2000
  const later = [
    { ...carrierReply.messages[0], id: 102, sent_at: '2024-01-31T12:00:00Z', text: '[no displayable text]', text_status: 'parse_error' },
    { ...carrierReply.messages[0], id: 103, sent_at: '2024-01-30T12:00:00Z', text: 'Second question' },
  ]
  const tail = await snapshot({ after_id: 101, service: 'sms', chat_id: 7 })
  await tail({ data: { anchor_id: 101, messages: later, truncated: false } })
  const burst = await statusOf(firstWatch.watch_id)
  assert.equal(burst.anchor_id, 99)
  assert.deepEqual(burst.messages, [...carrierReply.messages, ...later])
  time += 1100
  const overflow = await snapshot({ after_id: 103, service: 'sms', chat_id: 7 })
  await overflow({ data: { anchor_id: 103, messages: Array.from({ length: 20 },
    (_, i) => ({ ...later[1], id: 104 + i })), truncated: false } })
  const capped = await statusOf(firstWatch.watch_id)
  assert.equal(capped.messages.length, 20)
  assert.equal(capped.truncated, true)
  assert.equal(capped.next_after_id, capped.messages.at(-1).id)
  assert.equal(watchRow(firstWatch.watch_id).due, null)
  assert.equal((await stop(firstWatch.watch_id)).status, 'cancelled')
  assert.ok(!JSON.stringify(open('watch', watchRow(firstWatch.watch_id).packet)).includes('Fixture text'))

  for (const data of [
    { ...replyPage, anchor_id: 100 }, { ...replyPage, extra: 'ignored' }, carrierReply,
    { ...replyPage, messages: [incomingRow, incomingRow] },
    { ...replyPage, messages: [incomingRow, { ...incomingRow, id: 100 }] },
    { ...replyPage, messages: [incomingRow, { ...incomingRow, id: 102, chat_id: 8 }] },
    { ...replyPage, messages: [{ ...incomingRow, text_status: 'sensitive_redaction' }] },
    { ...replyPage, messages: [{ ...incomingRow, text_status: 'bad' }] },
    ...[{ id: 99 }, { id: 98 }, { chat_id: 8 }, { chat_id: undefined }, { from_me: true },
        { send_status: 'delivered' }].map((change) => ({ ...incomingRow, ...change }))
      .map((row) => ({ ...replyPage, messages: [row] })),
  ]) {
    const args = { ...anchor, chat_id: 7 }
    const { watch_id } = await start(args)
    const respond = await snapshot(args)
    await respond({ data }, 403)
    assert.equal((await statusOf(watch_id)).status, 'pending')
    await stop(watch_id)
    await respond({ data: replyPage }, 409)
  }
  for (const reason of ['read_failed', 'anchor_not_found', 'invalid_arguments']) {
    const { watch_id } = await start(anchor)
    const respond = await snapshot(anchor)
    await respond({ error: reason })
    const failed = await statusOf(watch_id)
    assert.equal(failed.status, 'failed')
    assert.equal(failed.error, reason)
    assert.equal(watchRow(watch_id).due, null)
  }
  const late = await start({ ...anchor, timeout_seconds: 1 })
  const lateReply = await snapshot(anchor)
  time += 1000
  await lateReply({ data: replyPage }, 409)
  assert.equal((await statusOf(late.watch_id)).status, 'expired')
  // Check the simultaneous limit, fair progress and stale ticket rejection.
  const running = await Promise.all([1, 2, 3, 4].map(() => start({ ...anchor, timeout_seconds: 900 })))
  assert.equal(new Set(running.map((r) => r.watch_id)).size, 4)
  error(await wait(anchor), 'watch_limit_reached')
  const staleReply = await snapshot(anchor)
  for (let n = 0; n < 3; n++) await (await snapshot(anchor))({ data: noReply })
  for (const watch of running) {
    assert.equal(watch.expires_at, time - 4 + 900000)
    const row = watchRow(watch.watch_id)
    assert.ok(row.ticket || row.due > time)
  }
  time += 9000
  await staleReply({ data: replyPage }, 409)
  for (const watch of running) {
    await stop(watch.watch_id)
    assert.equal((await stop(watch.watch_id)).status, 'cancelled')
  }
  time += 600001
  await check(poll(inboxPollPacket()), 204)
  assert.equal(sql.prepare('SELECT count(*) AS n FROM bridge_watches').get().n, 0)
  assert.equal(jobCount(), beforeWait + 1)
  assert.equal(mailbox(), undefined)
  console.log('PASS non-blocking reply watches, pinned anchors, foreground priority, cancellation, expiry and cleanup')
}

if (flag === '--swift') {
  const swift = (input) => {
    const child = spawnSync(arg, [], { input: JSON.stringify(input), encoding: 'utf8', timeout: 4000 })
    assert.equal(child.status, 0, child.stderr)
    return child.stdout
  }
  const swiftInbox = async () => {
    const enrollment = { owner, ...registration, token: randomBytes(32).toString('base64') }
    const input = { enrollment, time, challenge: randomUUID() }
    const res = await poll(swift(input), undefined, generalSMS)
    assert.equal(res.status, 200)
    const packet = await res.text()
    const answer = swift({ ...input, packet })
    await check(request('/bridge/result', answer, undefined, generalSMS), 204)
  }
  asleep = swiftInbox
  assert.deepEqual(success(await callInbox('status', {})).data, { ...reviewFlags, writes_enabled: false })
  asleep = swiftInbox
  const draft = success(await callInbox('draft', proposal)).data
  assert.equal(draft.text, proposal.text)
  assert.equal(draft.confirmation_name, 'Zoë Kim')
  assert.deepEqual(draft.recipients, [exampleRecipient])
  assert.ok(draft.expires_at > time)
  console.log('PASS authenticated Swift draft with fixture-only destination')
  for (const args of [proposal, phoneProposal, { short_code: '004321', text: exampleText }]) {
    asleep = swiftInbox
    const { source, data } = success(await callInbox('sms_draft', args, owner, generalSMS))
    assert.equal(source, 'SMS')
    assert.equal(data.text, args.text)
    assert.equal(data.short_code, args.short_code)
    assert.equal(data.recipient, args.short_code ? undefined : exampleRecipient)
    assert.equal(data.confirmation_name, args.contact ? 'Zoë Kim' : undefined)
    assert.ok(data.draft_id && data.expires_at > time)
  }
  console.log('PASS authenticated Swift SMS drafts by name, phone number and short code')
  const received = {
    id: 13,
    chat_id: 5,
    sent_at: '2026-01-10T02:03:04-08:00',
    text: 'Fixture only',
    from_me: false,
    unread: true,
    sender: '…1234',
    sender_name: 'Zoë Kim',
  }
  const reply = {
    id: 14,
    chat_id: 5,
    sent_at: '2026-01-10T02:04:05-08:00',
    text: 'Reply only',
    from_me: true,
  }
  for (const [args, data] of [
    [{}, { messages: [received], truncated: true }],
    [{ service: 'imessage' }, { messages: [received], truncated: true }],
    [smsRead, { messages: [{ ...received, ...smsRead }], truncated: true }],
    [
      smsThread,
      {
        messages: [{ ...received, ...smsRead }, { ...reply, ...smsRead, send_status: 'sent' }],
        truncated: false,
      },
    ],
    [{ contact: 'Zoë Kim' }, { messages: [received, reply], truncated: false }],
    [
      { contact: 'Zoë' },
      {
        messages: [],
        truncated: false,
        resolution: 'ambiguous',
        candidates: [
          { id: 5, name: 'Zoë Kim', peer: '…1234' },
          { id: 9, name: 'Zoë Jones', peer: '[email]' },
        ],
      },
    ],
    [
      { chat_id: 5, direction: 'received', limit: 1 },
      { messages: [received], truncated: true },
    ],
  ]) {
    const before = jobCount()
    asleep = swiftInbox
    assert.deepEqual(success(await call('recent_messages', args, owner, sending)), {
      source: args.service === 'sms' ? 'SMS' : 'iMessage',
      data,
    })
    assert.equal(jobCount() - before, 1)
  }
  asleep = swiftInbox
  assert.deepEqual(success(await call('recent_messages', { view: 'conversations' }, owner, sending)).data, {
    messages: [
      {
        id: 13,
        chat_id: 5,
        chat_name: 'Fixture team',
        is_group: true,
        is_preview: true,
        sent_at: '2026-01-10T02:03:04-08:00',
        text: 'Fixture only',
        from_me: false,
        unread: true,
        sender: '…1234',
        sender_name: 'Zoë Kim',
      },
    ],
    truncated: false,
  })
  assert.equal(mailbox(), undefined)
  console.log(
    'PASS Swift latest received, chronological contact thread, safe disambiguation, selected chat and grouped inbox',
  )
}
sql.close()
