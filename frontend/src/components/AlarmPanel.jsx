import React, { useCallback, useEffect, useState } from 'react'
import { format, parseISO } from 'date-fns'
import { api } from '../api/client.js'

// Console alarms recorded by the poller's alarm watch (poller/alarm_watch.py).
// "New" = reported by the console after the watch started and not yet
// acknowledged. Everything that was already in the console's history when
// the watch first ran is shown as history only, never as new.

const POLL_MS = 30_000

const card = {
  background: 'var(--brand-surface, #1e2130)', borderRadius: 10,
  padding: '14px 16px', border: '1.5px solid var(--brand-border, #2d3348)',
}
const btn = {
  padding: '5px 10px', borderRadius: 6, cursor: 'pointer', fontSize: 11, fontWeight: 600,
  border: '1px solid var(--brand-border, #374151)', background: 'transparent',
  color: 'var(--brand-text, #cbd5e1)',
}
const input = {
  background: 'var(--brand-surface-2, #0b0f19)', border: '1px solid var(--brand-border, #374151)',
  borderRadius: 6, color: 'var(--brand-text, #e2e8f0)', fontSize: 12, padding: '5px 7px',
}
const label = { fontSize: 10, color: 'var(--brand-text-dimmer, #64748b)', marginBottom: 3 }

function fmt(iso) {
  return iso ? format(parseISO(iso), 'MMM d, h:mm a') : '—'
}

function colorFor(ev) {
  if (ev.is_sudden_loss) return { fg: '#f87171', bg: '#450a0a', border: '#ef4444' }
  if (ev.category === 2) return { fg: '#fb923c', bg: '#431407', border: '#f97316' }
  return { fg: '#c4b5fd', bg: '#2e1065', border: '#a855f7' }
}

function AlarmRow({ ev, onAck }) {
  const isNew = !ev.is_baseline && ev.state === 'occurred' && !ev.acknowledged_at
  const c = isNew ? colorFor(ev) : { fg: 'var(--brand-text-dim, #94a3b8)', bg: 'transparent', border: 'var(--brand-border-soft, #1e2130)' }
  return (
    <div style={{
      display: 'flex', alignItems: 'center', gap: 10, padding: '8px 10px', marginBottom: 6,
      background: c.bg, border: `1px solid ${c.border}`, borderRadius: 8,
    }}>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ color: c.fg, fontWeight: isNew ? 700 : 500, fontSize: 12 }}>
          {ev.is_sudden_loss && isNew ? '⚠ ' : ''}{ev.label}
        </div>
        <div style={{ color: 'var(--brand-text-dimmer, #64748b)', fontSize: 10, marginTop: 2 }}>
          {ev.state === 'cleared' ? 'Cleared' : 'Occurred'} {fmt(ev.occurred_at)}
          {ev.is_baseline && ' · console history'}
          {ev.acknowledged_at && ` · acknowledged ${fmt(ev.acknowledged_at)}`}
        </div>
      </div>
      {isNew && (
        <button style={btn} onClick={() => onAck(ev.id)}>Acknowledge</button>
      )}
    </div>
  )
}

function WatchSettings({ status, onSaved }) {
  const [form, setForm] = useState({
    enabled: status.enabled,
    night_start: status.night_start,
    night_end: status.night_end,
    night_interval_minutes: status.night_interval_minutes,
    day_interval_minutes: status.day_interval_minutes,
    timezone: status.timezone,
  })
  const [err, setErr] = useState(null)
  const [saving, setSaving] = useState(false)
  const set = (k) => (e) => setForm(f => ({ ...f, [k]: e.target.type === 'checkbox' ? e.target.checked : e.target.value }))

  const save = async () => {
    setSaving(true); setErr(null)
    try {
      await api.updateAlarmSettings({
        ...form,
        night_interval_minutes: parseInt(form.night_interval_minutes, 10),
        day_interval_minutes: parseInt(form.day_interval_minutes, 10),
      })
      onSaved()
    } catch (e) { setErr(e.message) } finally { setSaving(false) }
  }

  return (
    <div style={{ background: 'var(--brand-well, #111827)', borderRadius: 8, padding: 12, marginTop: 10 }}>
      <label style={{ display: 'flex', gap: 8, alignItems: 'center', fontSize: 12, marginBottom: 10 }}>
        <input type="checkbox" checked={form.enabled} onChange={set('enabled')} /> Alarm watch on
      </label>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10 }}>
        <div><div style={label}>Night starts</div><input type="time" value={form.night_start} onChange={set('night_start')} style={input} /></div>
        <div><div style={label}>Night ends</div><input type="time" value={form.night_end} onChange={set('night_end')} style={input} /></div>
        <div><div style={label}>Night: check every (min)</div><input type="number" min="1" max="60" value={form.night_interval_minutes} onChange={set('night_interval_minutes')} style={{ ...input, width: 70 }} /></div>
        <div><div style={label}>Day: check every (min)</div><input type="number" min="1" max="1440" value={form.day_interval_minutes} onChange={set('day_interval_minutes')} style={{ ...input, width: 70 }} /></div>
        <div><div style={label}>Station time zone</div><input type="text" value={form.timezone} onChange={set('timezone')} style={{ ...input, width: 170 }} /></div>
      </div>
      {err && <div style={{ color: '#fca5a5', fontSize: 11, marginTop: 8 }}>{err}</div>}
      <div style={{ marginTop: 10 }}>
        <button style={{ ...btn, background: 'var(--brand-primary, #3b82f6)', border: 'none', color: '#fff' }} disabled={saving} onClick={save}>
          {saving ? 'Saving…' : 'Save'}
        </button>
      </div>
    </div>
  )
}

export default function AlarmPanel() {
  const [data, setData] = useState(null)
  const [status, setStatus] = useState(null)
  const [showHistory, setShowHistory] = useState(false)
  const [showSettings, setShowSettings] = useState(false)
  const [err, setErr] = useState(null)

  const load = useCallback(async () => {
    try {
      const [d, s] = await Promise.all([api.alarms(true, 200), api.alarmStatus()])
      setData(d); setStatus(s); setErr(null)
    } catch (e) { setErr(e.message) }
  }, [])

  useEffect(() => {
    load()
    const t = setInterval(load, POLL_MS)
    return () => clearInterval(t)
  }, [load])

  const ack = async (id) => { try { await api.ackAlarm(id); load() } catch (e) { setErr(e.message) } }
  const ackAll = async () => { try { await api.ackAllAlarms(); load() } catch (e) { setErr(e.message) } }
  const pollNow = async () => { try { await api.alarmPollNow(); load() } catch (e) { setErr(e.message) } }

  if (!data || !status) {
    return err ? <div style={{ ...card, color: '#fca5a5', fontSize: 12 }}>Alarms unavailable: {err}</div> : null
  }

  const events = data.events
  const fresh = events.filter(e => !e.is_baseline && e.state === 'occurred' && !e.acknowledged_at)
  const history = events.filter(e => !fresh.includes(e))
  const suddenLoss = data.unacknowledged_sudden_loss > 0

  const headerColor = suddenLoss ? '#ef4444' : fresh.length ? '#f97316' : '#22c55e'
  const headerText = suddenLoss
    ? `⚠ SUDDEN LOSS ALARM (${data.unacknowledged_sudden_loss})`
    : fresh.length ? `⚠ ${fresh.length} new alarm${fresh.length > 1 ? 's' : ''}` : 'No new alarms'

  return (
    <div style={{ ...card, border: `1.5px solid ${headerColor}66` }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
        <div style={{ width: 10, height: 10, borderRadius: '50%', background: headerColor, boxShadow: `0 0 6px ${headerColor}88` }} />
        <div style={{ fontWeight: 700, fontSize: 14, color: headerColor }}>{headerText}</div>
        <div style={{ flex: 1 }} />
        {fresh.length > 1 && <button style={btn} onClick={ackAll}>Acknowledge all</button>}
        <button style={btn} onClick={pollNow} disabled={status.poll_now_pending}>
          {status.poll_now_pending ? 'Checking…' : 'Check now'}
        </button>
        <button style={btn} onClick={() => setShowSettings(s => !s)}>Watch settings</button>
      </div>

      <div style={{ fontSize: 10, color: 'var(--brand-text-dimmer, #64748b)', marginTop: 6 }}>
        {status.enabled
          ? `Checking the console every ${status.night_interval_minutes} min from ${status.night_start} to ${status.night_end}, every ${status.day_interval_minutes} min otherwise`
          : 'Alarm watch is OFF'}
        {' · last check '}{fmt(status.last_poll_at)}
      </div>
      {status.last_error && (
        <div style={{ fontSize: 11, color: '#fca5a5', marginTop: 6, wordBreak: 'break-word' }}>
          Last check had a problem: {status.last_error}
        </div>
      )}
      {err && <div style={{ fontSize: 11, color: '#fca5a5', marginTop: 6 }}>{err}</div>}

      {showSettings && <WatchSettings status={status} onSaved={() => { setShowSettings(false); load() }} />}

      {fresh.length > 0 && (
        <div style={{ marginTop: 12 }}>
          {fresh.map(ev => <AlarmRow key={ev.id} ev={ev} onAck={ack} />)}
        </div>
      )}

      {history.length > 0 && (
        <div style={{ marginTop: 10 }}>
          <button style={{ ...btn, border: 'none', padding: 0, color: 'var(--brand-link, #93c5fd)' }} onClick={() => setShowHistory(h => !h)}>
            {showHistory ? 'Hide' : 'Show'} alarm history ({history.length})
          </button>
          {showHistory && (
            <div style={{ marginTop: 8, maxHeight: 360, overflowY: 'auto' }}>
              {history.map(ev => <AlarmRow key={ev.id} ev={ev} onAck={ack} />)}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
