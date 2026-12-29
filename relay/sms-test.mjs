// Synthetic receipts only. Use Node 24, an isolated database and no transport.
import assert from 'node:assert/strict'
import { randomBytes, randomUUID } from 'node:crypto'
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { runInNewContext } from 'node:vm'

const root = process.argv[2] || import.meta.dirname
const file = (name) => readFileSync(join(root, name), 'utf8')
const sql = new DatabaseSync(':memory:')
for (const name of readdirSync(join(root, 'drizzle')).filter((f) => f.endsWith('.sql')).sort())
  sql.exec(file('drizzle/' + name))
const owner = 'fixture-owner', device = randomUUID(), key = randomBytes(32)
const env = {
  BRIDGE_OWNER: owner,
  BRIDGE_DEVICE: JSON.stringify({ device, key: key.toString('base64') }),
  BRIDGE_ALLOW_SEND: '1', BRIDGE_ALLOW_SMS: '1',
  DB: { prepare(query) {
    const stmt = sql.prepare(query)
    return { bind: (...values) => ({
      first: () => stmt.get(...values) ?? null, run: () => ({ meta: stmt.run(...values) }),
    }) }
  } },
}
const source = file('worker/index.js').replace('export function createRelay', 'function createRelay')
  .replace('export default createRelay()', '')
function runtime() {
  return runInNewContext(source + '\n({config,open,startWatch,stopWatch,reserveSMS,abandonSMS,finishSMS,claimSMS,readSMS})', {
    Response, Request, URL, Headers, TextEncoder, TextDecoder, AbortController, crypto,
    btoa, atob, fetch: () => { throw Error('Unexpected network call') }, setTimeout, clearTimeout,
  })
}
let api = runtime(), t = 1800000000000
const c = await api.config(env)
const now = () => t
const rows = () => sql.prepare('SELECT * FROM sms_receipts').all()
const watches = () => sql.prepare('SELECT * FROM bridge_watches').all()
const mailbox = () => sql.prepare('SELECT * FROM bridge_mailbox').get()
const read = (send) => api.readSMS(env, send.args.draft_id, now)
const plain = (obj) => JSON.parse(JSON.stringify(obj))

async function reserve(watch_for_reply = true) {
  const args = { recipient: '+12025550123', text: 'Synthetic SMS', draft_id: randomUUID(), watch_for_reply }
  const result = { owner, device, ticket: randomUUID(), deadline: t + 8500 }
  assert.equal(await api.reserveSMS(env, args, result.ticket, result.deadline, now), true)
  return { args, result }
}
function slot({ result }, state = 'claimed') {
  sql.prepare("INSERT INTO bridge_mailbox(slot,ticket,deadline,state,packet) VALUES(1,?,?,?,'')")
    .run(result.ticket, result.deadline, state)
}
async function claim(send, race = false) {
  const poll = { time: t, challenge: randomUUID() }
  sql.prepare('INSERT INTO bridge_poll_guard(slot,seen) VALUES(1,?) ON CONFLICT(slot) DO UPDATE SET seen=excluded.seen')
    .run(poll.time)
  const run = () => api.claimSMS(env, c, poll, () => false, now)
  const responses = (await Promise.all(race ? [run(), run()] : [run()])).filter(Boolean)
  assert.equal(responses.length, send ? 1 : 0)
  if (!send) return
  const assignment = await api.open(c.key, 'assignment', await responses[0].text())
  assert.equal(assignment.challenge, poll.challenge)
  const job = await api.open(c.key, 'job', assignment.packet)
  assert.equal(job.op, 'check_sms_send')
  assert.deepEqual(plain(job.args), { correlation_id: send.args.draft_id })
  assert.notEqual(job.ticket, send.result.ticket)
  return { owner, device, ticket: job.ticket, deadline: job.deadline }
}
const finish = (receipt, data) => api.finishSMS(env, c, { ...receipt, data }, now)
const sent = { status: 'sent', message_id: 9876 }

// Busy acquisition can release its own reservation. Once enqueued, a retry
// with the same draft must not consume the original receipt or enqueue again.
const busy = await reserve()
await api.abandonSMS(env, busy.result.ticket)
assert.equal(await read(busy), null)
await assert.rejects(api.reserveSMS(env, { ...busy.args, watch_for_reply: 'true' }, randomUUID(), t + 5000, now))
const send = await reserve()
const { args, result } = send
slot(send, 'queued')
await api.abandonSMS(env, result.ticket)
assert.equal(await api.reserveSMS(env, args, randomUUID(), result.deadline, now), false)
assert.equal(rows().length, 1)
assert.deepEqual(plain(await read(send)), {
  status: 'queued', correlation_id: args.draft_id, queued_at: t, expires_at: t + 900000,
  check_with: 'check_sms_send', watch_status: 'awaiting_verification',
})
assert.equal(await api.readSMS({ ...env, BRIDGE_OWNER: 'other' }, args.draft_id, now), null)
assert.equal(await api.readSMS({ ...env, BRIDGE_ALLOW_SMS: '0' }, args.draft_id, now), null)
const row = rows()[0]
const packet = await api.open(c.key, 'sms-receipt', row.packet)
assert.ok(!JSON.stringify(row).includes(args.draft_id))
for (const value of [args.text, args.recipient]) assert.ok(!JSON.stringify([row, packet]).includes(value))
assert.equal(await finish(result, sent), false)
assert.equal(mailbox().state, 'queued')
sql.exec("UPDATE bridge_mailbox SET state='claimed'")
assert.equal(await finish({ ...result, device: randomUUID() }, sent), false)
assert.equal(await finish({ ...result, deadline: t + 10 }, sent), false)
assert.equal(await finish(result, { status: 'unverified' }), true)
assert.equal(mailbox(), undefined)
assert.equal(await finish(result, sent), false)
assert.equal((await read(send)).status, 'unverified')
assert.equal(watches().length, 0)
await claim(null)
t += 1000
const check = await claim(send, true)
assert.equal(await finish(check, { ...sent, text: args.text }), false)
assert.equal(await finish(check, { status: 'unknown' }), true)
await claim(null)
t += 2000
const retry = await claim(send)
assert.equal(await finish(check, sent), false)
assert.equal(await finish(retry, sent), true)
assert.equal(await finish(retry, sent), false)
api = runtime()
const receipt = await read(send)
assert.equal(receipt.status, 'sent')
assert.equal(receipt.verified_at, t)
assert.equal(receipt.message_id, sent.message_id)
assert.equal(receipt.watch_status, 'pending')
assert.equal(receipt.watch_id, packet.watchID)
assert.equal(receipt.check_with, undefined)
assert.equal(watches().length, 1)
const watch = await api.open(c.key, 'watch', watches()[0].packet)
assert.deepEqual(plain(watch.selector), { after_id: sent.message_id })
assert.equal(watch.data.service, 'sms')
assert.equal(watch.data.watch_id, receipt.watch_id)
assert.equal(watch.data.expires_at, receipt.watch_expires_at)
console.log('PASS encrypted SMS receipts, single verification lease, exact late confirmation and automatic watch')

// A missing foreground acknowledgement only causes a status query. The
// bridge never reconstructs the destination or repeats a submission.
const lost = await reserve(false)
t += 9000
assert.equal((await read(lost)).status, 'uncertain')
assert.equal(await finish(lost.result, sent), false)
const skipped = await claim(lost)
t += 9000
const next = await claim(lost)
assert.equal(await finish(skipped, sent), false)
assert.equal(await finish(next, sent), true)
assert.equal((await read(lost)).message_id, sent.message_id)
assert.equal((await read(lost)).watch_id, undefined)
const blocked = await reserve()
slot(blocked)
assert.equal(await api.finishSMS(env, c, { ...blocked.result, error: 'draft_unavailable' }, now), true)
assert.equal((await read(blocked)).status, 'blocked')
assert.equal((await read(blocked)).watch_status, 'not_started')
const failed = await reserve()
slot(failed)
assert.equal(await finish(failed.result, { status: 'failed' }), true)
assert.equal((await read(failed)).status, 'failed')
assert.equal(watches().length, 1)
t += 20000
await claim(null)
console.log('PASS lost submit result, lost verification result, terminal failures and no resend')

// Simulate a restart between persisting the automatic watch and completing
// the receipt. Recovery must reuse the existing ID, even at capacity.
for (let i = 0; i < 3; i++)
  assert.ok(await api.startWatch(env, { service: 'sms', after_id: i + 1 }, now))
const waiting = await reserve()
slot(waiting)
assert.equal(await finish(waiting.result, sent), true)
assert.equal((await read(waiting)).status, 'sent')
assert.equal((await read(waiting)).watch_status, 'watch_limit_reached')
sql.prepare('DELETE FROM bridge_watches WHERE id=?').run(watches()[1].id)
sql.exec('CREATE TRIGGER interrupt_watch BEFORE UPDATE OF due ON sms_receipts WHEN NEW.due IS NULL BEGIN SELECT RAISE(IGNORE); END')
t += 1000
await claim(null)
assert.equal(watches().length, 4)
const established = watches().at(-1).id
sql.exec('DROP TRIGGER interrupt_watch')
api = runtime()
t += 1000
await claim(null)
assert.equal((await read(waiting)).watch_id, established)
assert.equal(watches().length, 4)
await api.stopWatch(env, established, now)
assert.equal((await read(waiting)).watch_status, 'cancelled')
assert.equal((await read(waiting)).status, 'sent')
t += 900000
assert.equal(await read(waiting), null)
await claim(null)
assert.deepEqual(rows(), [])
console.log('PASS delayed watch capacity, idempotent restart and bounded receipt retention')
