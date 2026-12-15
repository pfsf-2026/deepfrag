<script setup>
// /coach/player/{id}/training — the personal training page (2026-12-12, Peter: "work more
// methodically and deliberately … a personal tracking page … movement, aim, strategy, tactics").
// One call to /api/players/{id}/training gives every number for the window, the window before it,
// one value per day, and where the player stands against the 30 players closest to their rating.
// The check-off log is private: only the owner (or an admin) can read or write it.
// SPA-only: served by the /coach/player/_fallback shell via _redirects.
const route = useRoute()
const id = computed(() => String(route.params.id || ''))
const { user, ready, authHeader, login, loggedIn } = useAuth()

const days = ref(30)
const mode = ref('1on1')
const map = ref('')
const data = ref(null)
const failed = ref(false)
const loading = ref(false)
const tz = typeof Intl !== 'undefined' ? (Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC') : 'UTC'

async function load() {
  if (!id.value) return
  loading.value = true
  failed.value = false
  try {
    data.value = await $fetch(`/api/players/${encodeURIComponent(id.value)}/training`, { params: { days: days.value, tz, map: map.value } })
  } catch { failed.value = true }
  loading.value = false
}
onMounted(load)
watch([id, days, map], load)
watch(mode, () => { map.value = '' })

const display = computed(() => data.value?.display || id.value)
useHead({ title: () => `${display.value} · Training · DeepFrag` })

// Focus, strengths and weaknesses follow the selected mode, by the same rule the API uses across both.
// Movement is read from duels only, so it counts under both modes.
const inMode = m => m.mode === mode.value || m.pillar === 'movement'
const ranked = computed(() => (data.value?.metrics || []).filter(m => m.pct != null && inMode(m)))
const weak = computed(() => ranked.value.filter(m => m.pct <= 35).sort((a, b) => a.pct - b.pct))
const ORDER = { movement: 0, strategy: 1, tactics: 2, aim: 3 }
const focus = computed(() => weak.value.reduce((best, m) => {
  const k = x => [Math.floor(x.pct / 10), ORDER[x.pillar], x.pct]
  if (!best) return m
  const a = k(m), b = k(best)
  for (let i = 0; i < 3; i++) if (a[i] !== b[i]) return a[i] < b[i] ? m : best
  return best
}, null))
const nextUp = computed(() => (data.value?.pillars || [])
  .map(p => weak.value.find(m => m.pillar === p.key && m.key !== focus.value?.key)).filter(Boolean))
const strengths = computed(() => ranked.value.filter(m => m.pct >= 65).sort((a, b) => b.pct - a.pct).slice(0, 6))
const weaknesses = computed(() => weak.value.slice(0, 6))
const pillars = computed(() => (data.value?.pillars || []).map(p => ({
  ...p,
  rows: (data.value?.metrics || []).filter(m => m.pillar === p.key && (m.mode === mode.value || p.key === 'movement')),
})).filter(p => p.rows.length))
const mapsForMode = computed(() => data.value?.maps?.[mode.value] || [])
const rec = computed(() => data.value?.record?.[mode.value] || { games: 0, wins: 0, losses: 0 })
const ICON = { movement: '🏃', aim: '🎯', strategy: '🛡️', tactics: '⚔️' }

function fmt(v, unit) {
  if (v == null) return '—'
  if (unit === 'x') return v.toFixed(2)
  const n = Math.abs(v) >= 100 ? Math.round(v) : Math.round(v * 10) / 10
  return unit === '%' ? `${n}%` : `${n}`
}
function tone(m) {
  if (m.pct == null) return ''
  return m.pct >= 65 ? 'good' : (m.pct <= 35 ? 'behind' : '')
}
// Change against the window before this one; green when it moved the right way.
function trend(m) {
  if (m.now == null || m.prev == null) return null
  const d = m.now - m.prev
  if (Math.abs(d) < 0.05) return { text: 'same', cls: '' }
  const better = m.better === 'low' ? d < 0 : d > 0
  const n = m.unit === 'x' ? Math.abs(d).toFixed(2) : (Math.abs(d) >= 100 ? Math.round(Math.abs(d)) : Math.round(Math.abs(d) * 10) / 10)
  return { text: `${d > 0 ? '▲' : '▼'} ${n}`, cls: better ? 'good' : 'behind' }
}
// One point per day that had games; drawn as a small line.
function spark(series) {
  const pts = (series || []).map((v, i) => [i, v]).filter(p => p[1] != null)
  if (pts.length < 2) return ''
  const ys = pts.map(p => p[1]); const lo = Math.min(...ys); const hi = Math.max(...ys)
  const span = hi - lo || 1; const w = (series.length - 1) || 1
  return pts.map(([i, v], k) => `${k ? 'L' : 'M'}${(i / w * 100).toFixed(1)},${(22 - (v - lo) / span * 20).toFixed(1)}`).join(' ')
}
const groupWords = m => (m.group === 'near' ? 'players near your rating' : 'all players')
function dayLabel(s) { return new Date(`${s}T12:00:00`).toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' }) }
const wl = d => (d ? `${d.wins}–${d.losses}` : '')

// ── the owner's log ──
const isOwner = computed(() => {
  const mine = (user.value?.canonical_id || '').toLowerCase()
  const cid = (data.value?.canonical_id || '').toLowerCase()
  return !!cid && (mine === cid || !!user.value?.is_admin)
})
const log = ref({})          // day -> { done, note }
const logLoaded = ref(false)
const saveState = ref('')
async function loadLog() {
  if (!isOwner.value) return
  try {
    const r = await $fetch(`/api/players/${encodeURIComponent(id.value)}/training/log`, { params: { days: 60 }, headers: authHeader() })
    log.value = Object.fromEntries((r.log || []).map(x => [x.day, { done: x.done || {}, note: x.note || '' }]))
    logLoaded.value = true
  } catch { logLoaded.value = false }
}
watch([isOwner, ready], loadLog, { immediate: true })
const today = computed(() => data.value?.today || '')
const todayLog = computed(() => log.value[today.value] || { done: {}, note: '' })
const note = ref('')
watch(todayLog, v => { note.value = v.note || '' }, { immediate: true })
async function save(done, text) {
  if (!today.value) return
  saveState.value = 'saving'
  log.value = { ...log.value, [today.value]: { done, note: text } }
  try {
    await $fetch(`/api/players/${encodeURIComponent(id.value)}/training/log`, { method: 'PUT', headers: authHeader(), body: { day: today.value, done, note: text } })
    saveState.value = 'saved'
  } catch { saveState.value = 'failed' }
}
function toggle(key) {
  const done = { ...todayLog.value.done }
  if (done[key]) delete done[key]; else done[key] = true
  save(done, note.value)
}
const saveNote = () => { if (note.value !== (todayLog.value.note || '')) save({ ...todayLog.value.done }, note.value) }
const blocks = computed(() => data.value?.plan?.blocks || [])
const totalMin = computed(() => blocks.value.reduce((s, b) => s + b.minutes, 0))
const doneCount = day => Object.keys(log.value[day]?.done || {}).length
// The last 28 days, oldest first, for the strip of squares.
const strip = computed(() => {
  if (!today.value) return []
  const t = new Date(`${today.value}T12:00:00`)
  return Array.from({ length: 28 }, (_, i) => {
    const d = new Date(t); d.setDate(t.getDate() - (27 - i))
    const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
    return { key, n: doneCount(key) }
  })
})
const weekDays = computed(() => strip.value.slice(-7).filter(d => d.n > 0).length)

// ── KovaaK's and strafe-coach sessions (their own endpoints; the page stands without them) ──
const kov = ref(null)
const sessions = ref([])
async function loadExtras() {
  kov.value = null; sessions.value = []
  const cid = encodeURIComponent(id.value)
  $fetch(`/api/players/${cid}/training/kovaaks`, { params: { tz } }).then(r => { kov.value = r }).catch(() => {})
  $fetch(`/api/players/${cid}/movement`, { params: { mode: '1on1' } }).then(r => { sessions.value = r?.trainer?.sessions || [] }).catch(() => {})
}
onMounted(loadExtras)
watch(id, loadExtras)
const kovTracked = computed(() => (kov.value?.scenarios || []).filter(s => s.runs > 0))
const kovOther = computed(() => (kov.value?.scenarios || []).filter(s => !s.runs))
function kovChange(s) {
  if (s.days.length < 2) return null
  const d = s.days[s.days.length - 1].avg - s.days[0].avg
  return { text: `${d >= 0 ? '▲' : '▼'} ${Math.round(Math.abs(d))}`, cls: d >= 0 ? 'good' : 'behind' }
}
const when = s => (s ? new Date(s).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) : '')
</script>

<template>
  <div class="page" data-page="training-tracker">
    <div class="head">
      <div class="crumbs">
        <NuxtLink :to="`/coach/player/${encodeURIComponent(id)}`" class="back">← AI Coach</NuxtLink><span class="sep">·</span>
        <NuxtLink :to="`/coach/player/${encodeURIComponent(id)}/games`" class="back">Games</NuxtLink><span class="sep">·</span>
        <NuxtLink :to="`/p/${encodeURIComponent(id)}`" class="back">Profile</NuxtLink>
      </div>
      <h1>{{ display }} <span class="h1sub">training</span></h1>
      <div class="bar">
        <div class="seg">
          <button v-for="m in ['1on1', '4on4']" :key="m" :class="{ on: mode === m }" @click="mode = m">{{ m }}</button>
        </div>
        <div class="seg">
          <button v-for="d in [7, 14, 30, 90]" :key="d" :class="{ on: days === d }" @click="days = d">{{ d }} days</button>
        </div>
        <select v-model="map" class="sel" aria-label="Map">
          <option value="">All maps</option>
          <option v-for="m in mapsForMode" :key="m.map" :value="m.map">{{ m.map }} ({{ m.games }})</option>
        </select>
        <span v-if="data" class="rec">{{ rec.games }} games · <b class="good">{{ rec.wins }}</b>–<b class="behind">{{ rec.losses }}</b></span>
        <span v-if="loading" class="muted">loading…</span>
      </div>
    </div>

    <p v-if="failed" class="card">The training numbers did not load. Try again in a minute.</p>

    <template v-if="data">
      <!-- one focus -->
      <section class="sec">
        <div class="sectitle">Your one focus <span class="muted">· the number furthest below {{ focus ? groupWords(focus) : 'your group' }}</span></div>
        <div v-if="focus" class="card focus">
          <div class="f-top">
            <div>
              <div class="f-name">{{ ICON[focus.pillar] }} {{ focus.label }} <small>{{ focus.mode }}</small></div>
              <p class="f-def">{{ focus.define }}</p>
            </div>
            <div class="f-nums">
              <div><b class="behind">{{ fmt(focus.you, focus.unit) }}</b><small>you</small></div>
              <div><b>{{ fmt(focus.median, focus.unit) }}</b><small>middle</small></div>
              <div><b>{{ fmt(focus.top, focus.unit) }}</b><small>top quarter</small></div>
            </div>
          </div>
          <p><b>Why it matters.</b> {{ focus.why }}</p>
          <p><b>What to do.</b> {{ focus.drill }}</p>
          <p v-if="nextUp.length" class="muted">After that: <span v-for="(m, i) in nextUp" :key="m.key">{{ i ? ', ' : '' }}{{ m.label.toLowerCase() }} ({{ m.mode }})</span>. One at a time.</p>
        </div>
        <div v-else class="card"><p class="nomargin">Nothing is far below your group right now. Keep the daily session going and pick the weakest row below as your focus.</p></div>
      </section>

      <!-- today's session -->
      <section class="sec">
        <div class="sectitle">Today's session <span class="muted">· {{ totalMin }} minutes, {{ data.plan.days_per_week }} days a week</span></div>
        <div class="card">
          <div v-for="b in blocks" :key="b.key" class="blk" :class="{ done: todayLog.done[b.key] }">
            <button v-if="isOwner" class="chk" :aria-pressed="!!todayLog.done[b.key]" :aria-label="`Done: ${b.title}`" @click="toggle(b.key)">{{ todayLog.done[b.key] ? '✓' : '' }}</button>
            <div class="blk-body">
              <div class="blk-title">{{ b.title }} <small>{{ b.minutes }} min</small></div>
              <div class="blk-how">{{ b.how }}</div>
            </div>
          </div>
          <template v-if="isOwner">
            <textarea v-model="note" class="note" rows="2" maxlength="2000" placeholder="One line about today: what went right, what went wrong." @blur="saveNote" />
            <div class="strip-row">
              <div class="strip" aria-label="Last 28 days">
                <span v-for="d in strip" :key="d.key" class="sq" :class="`n${Math.min(d.n, 5)}`" :title="`${d.key}: ${d.n} of ${blocks.length} blocks`" />
              </div>
              <span class="muted">{{ weekDays }} of {{ data.plan.days_per_week }} days in the last 7<template v-if="saveState === 'saved'"> · saved</template><template v-else-if="saveState === 'failed'"> · <b class="behind">not saved</b></template></span>
            </div>
            <p class="muted small nomargin">Only you can see the check marks and notes.</p>
          </template>
          <p v-else-if="ready && !loggedIn" class="muted small nomargin">This is your page? <a href="#" @click.prevent="login">Sign in with Discord</a> to check blocks off and keep notes.</p>
        </div>
      </section>

      <!-- do well / below -->
      <section class="sec two">
        <div>
          <div class="sectitle">What you do well</div>
          <div class="card">
            <p v-if="!strengths.length" class="muted nomargin">Nothing clearly above your group in this window.</p>
            <div v-for="m in strengths" :key="m.key" class="sw">
              <span>{{ ICON[m.pillar] }} {{ m.label }} <small>{{ m.mode }}</small></span>
              <span><b class="good">{{ fmt(m.you, m.unit) }}</b> <small>middle {{ fmt(m.median, m.unit) }} · better than {{ m.pct }} of 100</small></span>
            </div>
          </div>
        </div>
        <div>
          <div class="sectitle">Below your group</div>
          <div class="card">
            <p v-if="!weaknesses.length" class="muted nomargin">Nothing clearly below your group in this window.</p>
            <div v-for="m in weaknesses" :key="m.key" class="sw">
              <span>{{ ICON[m.pillar] }} {{ m.label }} <small>{{ m.mode }}</small></span>
              <span><b class="behind">{{ fmt(m.you, m.unit) }}</b> <small>middle {{ fmt(m.median, m.unit) }} · better than {{ m.pct }} of 100</small></span>
            </div>
          </div>
        </div>
      </section>

      <!-- pillars -->
      <section v-for="p in pillars" :key="p.key" class="sec">
        <div class="sectitle">{{ ICON[p.key] }} {{ p.label }} <span v-if="p.key === 'movement'" class="muted">· from your duels</span></div>
        <div class="card">
          <div class="row rhead">
            <span />
            <span>you</span><span>change</span><span>middle</span><span>top quarter</span><span class="hide-s">by day</span>
          </div>
          <details v-for="m in p.rows" :key="m.key" class="mrow">
            <summary class="row">
              <span class="lab">{{ m.label }}<small v-if="m.unit && m.unit !== '%' && m.unit !== 'x'"> {{ m.unit }}</small><small v-if="m.basis === 'year' && m.you != null" class="tag">last year</small></span>
              <b class="you" :class="tone(m)">{{ fmt(m.you, m.unit) }}</b>
              <span :class="trend(m)?.cls">{{ trend(m)?.text || '—' }}</span>
              <span class="ref">{{ fmt(m.median, m.unit) }}</span>
              <span class="ref">{{ fmt(m.top, m.unit) }}</span>
              <svg class="spark hide-s" viewBox="0 0 100 24" preserveAspectRatio="none" aria-hidden="true"><path v-if="spark(m.series)" :d="spark(m.series)" /></svg>
            </summary>
            <div class="more">
              <p>{{ m.define }}</p>
              <p><b>Why it matters.</b> {{ m.why }}</p>
              <p><b>What to do.</b> {{ m.drill }}</p>
              <p class="muted small">
                <template v-if="m.pct != null">Better than {{ m.pct }} of 100 {{ groupWords(m) }} ({{ m.group_size }} players). </template>
                <template v-else-if="m.you == null">Not enough games with this number yet. </template>
                <template v-if="m.prev != null">The {{ data.days }} days before: {{ fmt(m.prev, m.unit) }}. </template>
                <template v-if="m.year != null">Last year: {{ fmt(m.year, m.unit) }}. </template>
                {{ m.better === 'low' ? 'Lower is better.' : 'Higher is better.' }}
              </p>
            </div>
          </details>
        </div>
      </section>

      <!-- day by day -->
      <section class="sec">
        <div class="sectitle">Day by day <span class="muted">· wins–losses</span></div>
        <div class="card">
          <p v-if="!data.daily.length" class="muted nomargin">No games in this window.</p>
          <div v-else class="drow dhead"><span>day</span><span>1on1</span><span>4on4</span><span>2on2</span><span v-if="isOwner">session</span></div>
          <div v-for="d in data.daily" :key="d.day" class="drow">
            <span class="lab">{{ dayLabel(d.day) }}</span>
            <span>{{ wl(d.modes['1on1']) }}</span><span>{{ wl(d.modes['4on4']) }}</span><span>{{ wl(d.modes['2on2']) }}</span>
            <span v-if="isOwner" class="muted">{{ doneCount(d.day) ? `${doneCount(d.day)} of ${blocks.length}` : '' }}</span>
          </div>
          <p class="foot"><NuxtLink :to="`/coach/player/${encodeURIComponent(id)}/games`">Open the games and their reports →</NuxtLink></p>
        </div>
      </section>

      <!-- practice -->
      <section class="sec two">
        <div v-if="kov?.scenarios?.length">
          <div class="sectitle">KovaaK's <span class="muted">· {{ kov.user }} · runs at {{ kov.sens_cm360 || 'any' }} cm</span></div>
          <div class="card">
            <p v-if="!kovTracked.length" class="muted">No runs at your game sensitivity are stored yet. Play a scenario at {{ kov.sens_cm360 }} cm and it shows up here within the hour.</p>
            <div v-for="s in kovTracked" :key="s.scenario" class="kv">
              <span class="lab">{{ s.scenario }}<small> · <template v-if="s.block">{{ s.block.toUpperCase() }} block · </template>{{ s.runs }} runs · last {{ when(s.last) }}<template v-if="s.days[s.days.length - 1].acc != null"> · on target {{ s.days[s.days.length - 1].acc }}%</template></small></span>
              <span class="kv-n"><b>{{ Math.round(s.days[s.days.length - 1].avg) }}</b><small> last day avg</small></span>
              <span class="kv-n" :class="kovChange(s)?.cls">{{ kovChange(s)?.text || '—' }}</span>
              <span class="kv-n"><b>{{ Math.round(s.best) }}</b><small> best</small></span>
              <svg class="spark hide-s" viewBox="0 0 100 24" preserveAspectRatio="none" aria-hidden="true"><path v-if="spark(s.days.map(d => d.avg))" :d="spark(s.days.map(d => d.avg))" /></svg>
            </div>
            <p v-if="kovOther.length" class="foot muted small">Only played at another sensitivity, so not counted: {{ kovOther.map(s => s.scenario).join(', ') }}.</p>
            <p class="foot muted small">Change is the last day's average against the first day's. KovaaK's only shows the last 10 runs of a scenario, so the site copies new runs every hour.</p>
          </div>
        </div>
        <div v-if="sessions.length">
          <div class="sectitle">Strafe coach sessions <span class="muted">· {{ data.plan.coach_server }}</span></div>
          <div class="card">
            <div v-for="s in sessions" :key="s.start" class="sw">
              <span>{{ when(s.start) }} <small>{{ s.map }} · {{ Math.round(s.min) }} min</small></span>
              <span><b>{{ s.avg > 0 ? '+' : '' }}{{ Math.round(s.avg) }}</b> <small>a hop · {{ s.hops }} hops · best chain {{ s.best_chain }}</small></span>
            </div>
          </div>
        </div>
      </section>

      <p class="muted small">Compared with {{ data.group_note }}. Fight, item and movement numbers come from games with a demo; aim and the daily record come from every game. Tap a row for what it means and what to do.</p>
    </template>
  </div>
</template>

<style scoped>
.page { max-width: 1200px; margin: 0 auto; padding: 18px 16px 90px; }
.head { display: flex; flex-direction: column; gap: 8px; margin-bottom: 18px; }
.crumbs { display: flex; gap: 8px; align-items: baseline; font-size: 13px; flex-wrap: wrap; }
.back { color: var(--fg-2); text-decoration: none; font-weight: 600; }
.back:hover { color: var(--accent); }
.sep { color: var(--fg-3); }
h1 { font-size: clamp(24px, 5vw, 32px); font-weight: 900; margin: 0; letter-spacing: -0.01em; line-height: 1.1; }
.h1sub { color: var(--fg-3); font-weight: 600; font-size: 0.6em; text-transform: uppercase; letter-spacing: .08em; }
.bar { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; font-size: 13px; }
.seg { display: inline-flex; border: 1px solid var(--b, var(--border)); border-radius: 8px; overflow: hidden; }
.seg button { background: transparent; color: var(--fg-2); border: 0; padding: 6px 11px; font-size: 13px; font-weight: 600; cursor: pointer; }
.seg button.on { background: var(--accent); color: #111; }
.sel { background: var(--p2, var(--panel-2)); color: var(--fg); border: 1px solid var(--b, var(--border)); border-radius: 8px; padding: 6px 8px; font-size: 13px; }
.rec { color: var(--fg-2); font-variant-numeric: tabular-nums; }
.sec { margin-bottom: 22px; }
.sec.two { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 18px; }
.sectitle { font-size: 12px; text-transform: uppercase; letter-spacing: .06em; color: var(--fg-3); font-weight: 700; margin-bottom: 10px; }
.muted { color: var(--fg-3); font-weight: 500; text-transform: none; letter-spacing: 0; }
.small { font-size: 12.5px; }
.nomargin { margin: 0; }
.card { background: var(--p2, var(--panel-2)); border: 1px solid var(--b, var(--border)); border-radius: 10px; padding: 16px; font-size: 14px; line-height: 1.5; }
.card p { margin: 0 0 8px; }
.card p:last-child { margin-bottom: 0; }
.good { color: var(--win); }
.behind { color: var(--loss); }
small { color: var(--fg-3); font-size: 11.5px; font-weight: 500; }
.focus { border-color: var(--accent); }
.f-top { display: flex; justify-content: space-between; gap: 16px; flex-wrap: wrap; margin-bottom: 10px; }
.f-name { font-size: 18px; font-weight: 800; }
.f-def { color: var(--fg-2); max-width: 60ch; }
.f-nums { display: flex; gap: 18px; text-align: right; font-variant-numeric: tabular-nums; }
.f-nums b { display: block; font-size: 20px; }
.blk { display: flex; gap: 12px; align-items: flex-start; padding: 9px 0; border-top: 1px solid var(--b, var(--border)); }
.blk:first-child { border-top: 0; padding-top: 0; }
.chk { flex: none; width: 26px; height: 26px; border-radius: 6px; border: 1.5px solid var(--fg-3); background: transparent; color: #111; font-weight: 900; cursor: pointer; line-height: 1; }
.blk.done .chk { background: var(--win); border-color: var(--win); }
.blk-title { font-weight: 700; }
.blk.done .blk-title { color: var(--fg-2); }
.blk-how { color: var(--fg-2); font-size: 13px; }
.note { width: 100%; box-sizing: border-box; margin-top: 12px; background: transparent; color: var(--fg); border: 1px solid var(--b, var(--border)); border-radius: 8px; padding: 8px 10px; font: inherit; font-size: 13.5px; resize: vertical; }
.strip-row { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; margin: 10px 0 6px; font-size: 12.5px; }
.strip { display: grid; grid-template-columns: repeat(28, 10px); gap: 3px; }
.sq { width: 10px; height: 10px; border-radius: 2px; background: var(--b, var(--border)); }
.sq.n1, .sq.n2 { background: color-mix(in srgb, var(--win) 45%, transparent); }
.sq.n3, .sq.n4 { background: color-mix(in srgb, var(--win) 75%, transparent); }
.sq.n5 { background: var(--win); }
.sw { display: flex; justify-content: space-between; gap: 12px; align-items: baseline; padding: 7px 0; border-top: 1px solid var(--b, var(--border)); font-size: 13.5px; color: var(--fg-2); }
.sw:first-child { border-top: 0; padding-top: 0; }
.sw > span:last-child { text-align: right; font-variant-numeric: tabular-nums; }
.sw b { font-size: 15px; color: var(--fg); }
.sw b.good { color: var(--win); }
.sw b.behind { color: var(--loss); }
.row { display: grid; grid-template-columns: minmax(0, 1fr) 62px 62px 62px 84px 110px; gap: 8px; align-items: center; padding: 8px 0; font-size: 13.5px; }
.row > :not(.lab):not(svg) { text-align: right; font-variant-numeric: tabular-nums; }
.rhead { padding: 0 0 4px; font-size: 11px; text-transform: uppercase; letter-spacing: .05em; color: var(--fg-3); font-weight: 700; }
.mrow { border-top: 1px solid var(--b, var(--border)); }
.mrow summary { cursor: pointer; list-style: none; }
.mrow summary::-webkit-details-marker { display: none; }
.lab { color: var(--fg-2); min-width: 0; overflow-wrap: anywhere; }
.tag { margin-left: 6px; border: 1px solid var(--b, var(--border)); border-radius: 4px; padding: 0 4px; }
.you { font-size: 15px; color: var(--fg); }
.ref { color: var(--fg-3); }
.spark { width: 110px; height: 24px; }
.spark path { fill: none; stroke: var(--accent); stroke-width: 1.5; vector-effect: non-scaling-stroke; }
.more { padding: 2px 0 12px; color: var(--fg-2); font-size: 13.5px; max-width: 78ch; }
.kv { display: grid; grid-template-columns: minmax(0, 1fr) 92px 60px 76px 90px; gap: 8px; align-items: center; padding: 7px 0; border-top: 1px solid var(--b, var(--border)); font-size: 13.5px; }
.kv:first-of-type { border-top: 0; padding-top: 0; }
.kv-n { text-align: right; font-variant-numeric: tabular-nums; }
.kv .spark { width: 90px; }
.drow { display: grid; grid-template-columns: minmax(0, 1.4fr) repeat(4, minmax(0, 1fr)); gap: 8px; padding: 7px 0; border-top: 1px solid var(--b, var(--border)); font-size: 13.5px; font-variant-numeric: tabular-nums; }
.dhead { border-top: 0; padding-top: 0; font-size: 11px; text-transform: uppercase; letter-spacing: .05em; color: var(--fg-3); font-weight: 700; }
.foot { margin-top: 12px !important; font-size: 13px; }
.foot a, .card a { color: var(--accent); text-decoration: none; }
@media (min-width: 720px) { .page { padding: 24px 32px 100px; } }
@media (max-width: 560px) {
  .card { padding: 13px 12px; }
  .hide-s { display: none; }
  .row { grid-template-columns: minmax(0, 1fr) 50px 50px 50px 54px; gap: 6px; font-size: 13px; }
  .rhead { font-size: 10px; letter-spacing: .02em; }
  .strip { grid-template-columns: repeat(14, 10px); }
  .kv { grid-template-columns: minmax(0, 1fr) 70px 50px 60px; gap: 6px; }
}
</style>
