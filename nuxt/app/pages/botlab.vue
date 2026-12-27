<script setup>
// Bot lab (2026-12-25, Peter): "a dashboard, to monitor all the games, judgements ... a total rating of
// the top bot, your best estimate, near the top ... with colors, and an interesting looking set of
// graphs", plus the iMac's load. Open to anyone with the link (Peter, 2026-12-26); it is linked from
// nowhere and asks search engines to stay away. The lab itself is private and stays on the iMac; its feeder posts results and this
// page only draws them. Colour follows the thing, not the chart: orange is the lab's best bot, the
// warm grey is the stock skill-10 bot it started from, blue is the machine, green/amber/red are states.
useHead({ title: 'Bot lab · DeepFrag', meta: [{ name: 'robots', content: 'noindex' }] })

const lab = ref(null)
const machine = ref(null)
const state = ref('loading')                    // loading | ok | error
const got = reactive({ lab: 0, labAge: 0, machine: 0, machineAge: 0 })
const now = ref(Date.now())
const tables = reactive({})                     // which cards show their numbers instead of the picture

async function pull(part) {
  try {
    const r = await $fetch(`/api/botlab?part=${part}`)
    if (r.lab) { lab.value = r.lab.data; got.lab = Date.now(); got.labAge = r.lab.age_seconds }
    if (r.machine) { machine.value = r.machine.data; got.machine = Date.now(); got.machineAge = r.machine.age_seconds }
    state.value = 'ok'
  } catch {
    if (state.value !== 'ok') state.value = 'error'
  }
}

let timers = []
onMounted(async () => {
  await pull('all')
  timers = [
    setInterval(() => { now.value = Date.now() }, 1000),
    setInterval(() => { if (!document.hidden && state.value === 'ok') pull('machine') }, 3000),
    setInterval(() => { if (!document.hidden) pull(state.value === 'ok' ? 'lab' : 'all') }, 20000),
  ]
})
onBeforeUnmount(() => timers.forEach(clearInterval))

// ── words and numbers ────────────────────────────────────────────────────────
const n0 = v => (v == null ? '–' : Math.round(v).toLocaleString('en-US'))
const r10 = v => (v == null ? null : Math.round(v / 10) * 10)
const pct = (v, d = 1) => (v == null ? '–' : (100 * v).toFixed(d) + '%')
const gb = v => (v / 1024 ** 3).toFixed(v > 100 * 1024 ** 3 ? 0 : 1)
function ago(s) {
  if (s == null) return 'never'
  if (s < 6) return 'just now'
  if (s < 90) return `${Math.round(s)} s ago`
  if (s < 5400) return `${Math.round(s / 60)} min ago`
  return `${Math.round(s / 3600)} h ago`
}
const labAge = computed(() => (got.lab ? got.labAge + (now.value - got.lab) / 1000 : null))
const machineAge = computed(() => (got.machine ? got.machineAge + (now.value - got.machine) / 1000 : null))
const feedQuiet = computed(() => machineAge.value != null && machineAge.value > 150)

const top = computed(() => lab.value?.top)
const search = computed(() => lab.value?.search)
const bot = name => lab.value?.bots?.find(b => b.name === name)
const VERDICT = {
  accepted: { word: 'kept', cls: 'good', mark: '✓' },
  rejected: { word: 'thrown out', cls: 'mute', mark: '×' },
  'not accepted': { word: 'undecided', cls: 'warn', mark: '?' },
}

// ── one tooltip for every chart ──────────────────────────────────────────────
const tip = reactive({ on: false, x: 0, y: 0, head: '', rows: [] })
function showTip(ev, head, rows) {
  const box = ev.currentTarget.closest('.lab').getBoundingClientRect()
  const p = ev.clientX != null && ev.clientX !== 0 ? ev : ev.currentTarget.getBoundingClientRect()
  tip.x = Math.min(Math.max((p.clientX ?? p.left + p.width / 2) - box.left, 110), box.width - 110)
  tip.y = (p.clientY ?? p.top) - box.top
  tip.head = head; tip.rows = rows; tip.on = true
}
const hideTip = () => { tip.on = false }

// ── the rating strips: where the best bot sits, against people and against bots ─────────────
const strip = computed(() => {
  const L = lab.value
  if (!L?.top) return null
  const s10 = bot('stock10'), s20 = bot('stock20'), t = L.top
  const people = [], bots = []
  if (s10?.people) people.push({ name: 'Stock skill 10', v: s10.people.rating, kind: 'stock' })
  if (s20?.people) people.push({ name: 'Stock skill 20', v: s20.people.rating, kind: 'other' })
  for (const m of L.markers || []) people.push({ name: m.name, v: m.rating, kind: 'person' })
  if (t.people && t.name !== 'stock10') people.push({ name: t.name, v: t.people.rating, low: t.people.low, high: t.people.high, kind: 'top' })
  if (s10?.ceiling != null) bots.push({ name: 'Stock skill 10', v: s10.ceiling, kind: 'stock' })
  if (s20?.ceiling != null) bots.push({ name: 'Stock skill 20', v: s20.ceiling, kind: 'other' })
  if (t.ceiling != null && t.name !== 'stock10') bots.push({ name: t.name, v: t.ceiling, kind: 'top' })
  const all = [...people, ...bots].flatMap(m => [m.v, m.low ?? m.v, m.high ?? m.v])
  const lo = Math.max(0, Math.floor((Math.min(...all) - 120) / 100) * 100)
  const hi = Math.ceil((Math.max(...all) + 120) / 100) * 100
  const x = v => 100 * (Math.min(Math.max(v, lo), hi) - lo) / (hi - lo)
  const ticks = []
  for (let v = Math.ceil(lo / 200) * 200; v <= hi; v += 200) ticks.push(v)
  const divisions = (L.humans?.divisions || []).filter(d => d.from > lo && d.from < hi)
  return { lo, hi, x, ticks, divisions, rows: [
    { label: 'Against people', note: 'estimate', marks: people },
    { label: 'Against bots', note: 'ceiling', marks: bots },
  ] }
})

// ── how fast it hops: the speed bot on the map Speed, version by version ─────
// (2026-12-26, Peter) "you should have a part of dashboard showing top achieved bh speed on the map Speed. so
// we know how we're doing". Every version is measured the same way, so the rows can be compared.
const SW = ref(720)
const splot = ref(null)
let swatcher = null
onMounted(() => {
  swatcher = new ResizeObserver(es => { for (const e of es) SW.value = Math.max(280, Math.round(e.contentRect.width)) })
  watch(splot, el => { if (el) swatcher.observe(el) }, { immediate: true })
})
onBeforeUnmount(() => swatcher?.disconnect())
const S = { l: 46, r: 16, t: 14, b: 26, h: 240 }
const speed = computed(() => {
  const vs = lab.value?.speed?.versions
  if (!vs?.length) return null
  const now = vs[vs.length - 1], was = vs.length > 1 ? vs[0] : null      // beside the first one: the last few lie on top of each other
  const best = vs.reduce((a, b) => (b.top > a.top ? b : a))
  const hi = Math.ceil(Math.max(...[now, was].filter(Boolean).flatMap(v => v.curve.map(p => p[3])), 600) / 200) * 200
  const x = s => S.l + (SW.value - S.l - S.r) * s / now.seconds
  const y = v => S.t + (S.h - S.t - S.b) * (1 - v / hi)
  const line = v => 'M' + [[0, 0], ...v.curve].map(p => `${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join(' L')      // from a standstill
  const band = 'M' + [[0, 0, 0, 0], ...now.curve].map(p => `${x(p[0]).toFixed(1)},${y(p[3]).toFixed(1)}`).join(' L')
    + ' L' + [...now.curve].reverse().map(p => `${x(p[0]).toFixed(1)},${y(p[2]).toFixed(1)}`).join(' L') + ' Z'
  const xt = [], yt = []
  for (let s = 0; s <= now.seconds; s += 10) xt.push(s)
  for (let v = 0; v <= hi; v += hi > 1200 ? 400 : 200) yt.push(v)
  const scale = Math.ceil(Math.max(...vs.map(v => v.top)) / 200) * 200
  return { vs, now, was, best, x, y, xt, yt, line, band, scale, rows: [...vs].reverse().slice(0, 8), long: now.real?.top300 ? now.real : null }
})
const vname = v => 'Version ' + v.key.replace(/^v/, '')
const shover = ref(null)                         // the second under the pointer
function speedTip(ev, p) {
  const r = speed.value, w = r.was?.curve.find(q => q[0] === p[0])
  showTip(ev, `${p[0]} s after the start`, [[n0(p[1]), `middle of ${r.now.runs} runs`], [`${n0(p[2])} to ${n0(p[3])}`, 'slowest and fastest run'],
    ...(w ? [[n0(w[1]), vname(r.was).toLowerCase()]] : [])])
}
function onSpeed(ev) {
  const r = speed.value, box = ev.currentTarget.getBoundingClientRect()
  const s = (ev.clientX - box.left - S.l) / (SW.value - S.l - S.r) * r.now.seconds
  shover.value = r.now.curve.reduce((a, b) => (Math.abs(b[0] - s) < Math.abs(a[0] - s) ? b : a))
  speedTip(ev, shover.value)
}
const offSpeed = () => { shover.value = null; hideTip() }
const day = d => new Date(d).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })

// ── the search over time: two pictures on one candidate axis ─────────────────
const W = ref(720)
const plot = ref(null)
let watcher = null
onMounted(() => {
  watcher = new ResizeObserver(es => { for (const e of es) W.value = Math.max(320, Math.round(e.contentRect.width)) })
  watch(plot, el => { if (el) watcher.observe(el) }, { immediate: true })
})
onBeforeUnmount(() => watcher?.disconnect())

const M = { l: 46, r: 16, t: 14, b: 26 }
const H1 = 190, H2 = 190
const run = computed(() => {
  const h = search.value?.history || []
  const start = bot('stock10')?.ceiling ?? null
  const last = Math.max(10, h.length ? h[h.length - 1].k : 0)
  const x = k => M.l + (W.value - M.l - M.r) * k / last
  const xt = []
  const step = last <= 12 ? 2 : last <= 40 ? 5 : last <= 120 ? 20 : last <= 400 ? 50 : 100
  for (let k = 0; k <= last; k += step) xt.push(k)
  // the best bot's rating against bots after each candidate
  const vals = [start, ...h.map(c => c.champion_ceiling)].filter(v => v != null)
  let lo = Math.min(...vals, start ?? Infinity), hi = Math.max(...vals, start ?? -Infinity)
  if (!isFinite(lo)) { lo = 800; hi = 900 }
  lo = Math.floor((lo - 30) / 50) * 50; hi = Math.ceil((hi + 30) / 50) * 50
  const y1 = v => M.t + (H1 - M.t - M.b) * (1 - (v - lo) / (hi - lo))
  const yt1 = []
  const ystep = (hi - lo) <= 200 ? 50 : (hi - lo) <= 500 ? 100 : 200
  for (let v = lo; v <= hi; v += ystep) yt1.push(v)
  let d = start != null ? `M${x(0)},${y1(start)}` : ''
  let prev = start
  for (const c of h) {
    if (c.champion_ceiling == null) continue
    d += (d ? ` H${x(c.k)}` : `M${x(c.k)},${y1(c.champion_ceiling)}`)
    if (c.champion_ceiling !== prev) d += ` V${y1(c.champion_ceiling)}`
    prev = c.champion_ceiling
  }
  if (d && h.length) d += ` H${x(last)}`
  const y2 = v => M.t + (H2 - M.t - M.b) * (1 - v)
  return { h, start, last, x, xt, y1, yt1, lo, hi, d, y2, now: prev,
    kept: h.filter(c => c.decision === 'accepted') }
})
const hover = ref(null)                          // the candidate under the pointer, in both pictures
function onPlot(ev) {
  const r = run.value
  if (!r.h.length) return
  const box = ev.currentTarget.getBoundingClientRect()
  const k = Math.round((ev.clientX - box.left - M.l) / (W.value - M.l - M.r) * r.last)
  const c = r.h.reduce((a, b) => (Math.abs(b.k - k) < Math.abs(a.k - k) ? b : a))
  hover.value = c
  showTip(ev, `Candidate ${c.k}`, [
    [VERDICT[c.decision].word, ''],
    [pct(c.win_share), `of ${n0(c.matches)} matches against ${c.against}`],
    [n0(c.champion_ceiling), 'best bot against bots, after it'],
  ])
}
function plotKey(ev) {
  const r = run.value
  if (!r.h.length || !['ArrowLeft', 'ArrowRight'].includes(ev.key)) return
  const i = hover.value ? r.h.indexOf(hover.value) : r.h.length - 1
  hover.value = r.h[Math.min(r.h.length - 1, Math.max(0, i + (ev.key === 'ArrowRight' ? 1 : -1)))]
  ev.preventDefault()
}
const offPlot = () => { hover.value = null; hideTip() }
const recent = computed(() => (search.value?.history || []).slice(-8).reverse())

// ── dials and percentiles: from the stock bot to the best bot ────────────────
const dials = computed(() => (top.value?.dials || []).map(d => ({
  ...d, a: 100 * (d.stock - d.low) / (d.high - d.low), b: 100 * (d.now - d.low) / (d.high - d.low),
  from: d.switch ? (d.stock ? 'on' : 'off') : String(+d.stock.toFixed(2)),
  to: d.switch ? (d.now ? 'on' : 'off') : String(+d.now.toFixed(2)),
})))
const scales = computed(() => {
  const s10 = bot('stock10')?.percentiles, t = top.value?.percentiles
  if (!s10 || !lab.value?.scales) return []
  return lab.value.scales.map(s => ({ words: s.words, a: s10[s.key], b: t ? t[s.key] : null }))
})
const realMax = computed(() => Math.ceil((Math.max(1100, ...(lab.value?.real || []).map(r => r.high)) + 50) / 400) * 400)

// ── the iMac ─────────────────────────────────────────────────────────────────
const WHO = { 'game servers': 'c1', 'lab scripts': 'c2', 'demo reader': 'c3', Claude: 'c4', 'everything else': 'c5' }
const who = computed(() => {
  const m = machine.value
  if (!m) return []
  const cores = m.cores.length || 1
  return m.who.filter(w => w.cores >= 0.005).map(w => ({ ...w, cls: WHO[w.name] || 'c5', share: Math.min(100, 100 * w.cores / cores) }))
})
const trail = computed(() => {
  const t = machine.value?.trail || []
  if (t.length < 2) return null
  const w = 260, h = 56, x = i => (w * i) / (t.length - 1), y = v => h - 2 - (h - 6) * v / 100
  const line = t.map((p, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(p[1]).toFixed(1)}`).join(' ')
  return { w, h, line, area: `${line} L${w},${h} L0,${h} Z`, minutes: Math.max(1, Math.round((t[t.length - 1][0] - t[0][0]) / 60)), t, x, y }
})
function meter(used, total) {
  const share = total ? used / total : 0
  return { share, cls: share >= 0.95 ? 'bad' : share >= 0.85 ? 'warn' : 'fine', word: share >= 0.95 ? 'nearly full' : share >= 0.85 ? 'high' : 'fine' }
}
const memory = computed(() => machine.value && meter(machine.value.memory.used, machine.value.memory.total))
const disk = computed(() => machine.value && meter(machine.value.disk.used, machine.value.disk.total))
</script>

<template>
  <div class="lab">
    <div class="head">
      <div>
        <h1>Bot lab</h1>
        <p class="sub">Private. What the lab on the iMac is doing right now and what it has found so far.</p>
      </div>
      <div v-if="state === 'ok'" class="fresh">
        <span class="chip" :class="feedQuiet ? 'warn' : 'good'"><i>{{ feedQuiet ? '!' : '●' }}</i>{{ feedQuiet ? 'feed quiet' : 'live' }}</span>
        <span class="muted">results {{ ago(labAge) }} · machine {{ ago(machineAge) }}</span>
      </div>
    </div>

    <div v-if="state === 'loading'" class="pad muted">Loading…</div>
    <div v-else-if="state === 'error'" class="pad muted">Could not reach the API. It will keep trying while this page is open.</div>
    <div v-else-if="!lab" class="pad muted">The lab has not sent anything yet. On the iMac: <code>./lab dash start</code></div>

    <template v-else>
      <!-- ── the headline ── -->
      <section class="hero">
        <div class="card lead">
          <div class="label">The lab's best bot</div>
          <div class="who"><span class="dot top" />{{ top.name }}</div>
          <div class="figure">
            <span class="num">{{ top.people ? n0(r10(top.people.rating)) : '–' }}</span>
            <span class="unit">rating against people<br><b>estimate</b>, {{ top.people?.division || 'no division' }}</span>
          </div>
          <div v-if="top.people" class="range">
            likely between <b>{{ n0(r10(Math.max(0, top.people.low))) }}</b> and <b>{{ n0(r10(top.people.high)) }}</b>
          </div>
          <p v-if="top.note" class="note">{{ top.note }}</p>
          <details class="how">
            <summary>How this is worked out</summary>
            <p>{{ lab.people_basis?.words || 'No real games against people to anchor it yet.' }}</p>
          </details>
        </div>
        <div class="card tile">
          <div class="label">Against bots</div>
          <div class="value">{{ n0(top.ceiling) }}</div>
          <div class="hint">A ceiling: what its edge over the stock bot would be worth if all of it carried over to people. {{ top.ceiling_division }}.</div>
        </div>
        <div class="card tile">
          <div class="label">Beats stock skill 10</div>
          <div class="value">{{ top.vs_stock10 ? pct(top.vs_stock10.win_share) : '–' }}</div>
          <div v-if="top.vs_stock10" class="hint">of {{ n0(top.vs_stock10.matches) }} fresh matches; between {{ pct(top.vs_stock10.interval[0]) }} and {{ pct(top.vs_stock10.interval[1]) }}.</div>
          <div v-else class="hint">It is the stock bot.</div>
        </div>
        <div class="card tile">
          <div class="label">Search</div>
          <div class="value small">
            <span class="chip" :class="search?.running ? 'good' : 'mute'"><i>{{ search?.running ? '●' : '■' }}</i>{{ search?.running ? 'running' : 'stopped' }}</span>
          </div>
          <div v-if="search?.in_play" class="hint">Candidate {{ search.in_play.k }} is playing {{ search.in_play.against }}.<span v-if="search.per_hour"> About {{ search.per_hour }} candidates an hour.</span></div>
          <div v-else-if="search" class="hint">{{ search.last_stop ? 'Last stop: ' + search.last_stop + '.' : 'Between candidates.' }}</div>
          <div v-else class="hint">No search has been started.</div>
        </div>
      </section>

      <!-- ── how fast it hops ── -->
      <section v-if="speed" class="two wide">
        <div class="card">
          <div class="cardhead">
            <h2>Top hopping speed <span class="muted">on the map Speed</span></h2>
            <button class="toggle" @click="tables.speed = !tables.speed">{{ tables.speed ? 'picture' : 'numbers' }}</button>
          </div>
          <p class="lede">A flat ring built for speed. The bot starts from a standstill and only hops: no rockets, no enemy. Each version makes {{ speed.now.runs }} runs of {{ speed.now.seconds }} seconds. Running without hopping is 320.</p>
          <div class="spd">
            <div><b>{{ n0(speed.now.top) }}</b><span>top speed, best run<br>{{ n0(speed.now.top_typical) }} in a typical run</span></div>
            <div><b>{{ n0(speed.now.average) }}</b><span>average speed over<br>the whole run</span></div>
            <div><b>{{ n0(speed.now.chain400) }}</b><span>units, longest chain in<br>{{ speed.now.seconds }} s, never under 400</span></div>
            <div><b>{{ speed.now.to500 == null ? '–' : speed.now.to500 + ' s' }}</b><span>from standing still<br>to 500</span></div>
          </div>
          <template v-if="!tables.speed">
            <div class="plotname">Speed, second by second</div>
            <div ref="splot" class="plots">
              <svg :width="SW" :height="S.h" role="img" :aria-label="`Speed over a run: 500 after ${speed.now.to500} seconds, top ${speed.now.top}`" @pointermove="onSpeed" @pointerleave="offSpeed">
                <g v-for="v in speed.yt" :key="'sy' + v">
                  <line :x1="S.l" :x2="SW - S.r" :y1="speed.y(v)" :y2="speed.y(v)" class="grid" />
                  <text :x="S.l - 8" :y="speed.y(v) + 4" class="tick" text-anchor="end">{{ n0(v) }}</text>
                </g>
                <path :d="speed.band" class="sband" />
                <line v-if="shover" :x1="speed.x(shover[0])" :x2="speed.x(shover[0])" :y1="S.t" :y2="S.h - S.b" class="cross" />
                <path v-if="speed.was" :d="speed.line(speed.was)" class="line was" />
                <path :d="speed.line(speed.now)" class="line" />
                <circle v-if="shover" :cx="speed.x(shover[0])" :cy="speed.y(shover[1])" r="5" class="keptdot" />
                <text v-for="s in speed.xt" :key="'sx' + s" :x="speed.x(s)" :y="S.h - 6" class="tick" text-anchor="middle">{{ s }}{{ s ? '' : ' s' }}</text>
              </svg>
              <div class="legend">
                <span><i class="skey" />{{ vname(speed.now).toLowerCase() }}, middle of its {{ speed.now.runs }} runs</span><span><i class="skey wide" />slowest to fastest run</span>
                <span v-if="speed.was"><i class="skey was" />{{ vname(speed.was).toLowerCase() }}, the first</span>
              </div>
            </div>
            <p class="foot"><template v-if="speed.now.walls >= 0.5">It touches a wall {{ speed.now.walls }} times a run on average and has to build its speed again. </template><template v-else>It hardly ever touches a wall in these runs. </template><template v-if="speed.now.real?.avg60">These runs are made faster than real time. At the game's normal pace it is a little slower: {{ n0(speed.now.real.avg60) }} average and {{ n0(speed.now.real.top60) }} top over a minute.</template></p>
          </template>
          <table v-else class="num">
            <thead><tr><th>Version</th><th>Top, best run</th><th>Top, typical run</th><th>Average</th><th>Chain over 400</th><th>Chain over 500</th><th>To 500</th><th>Walls a run</th></tr></thead>
            <tbody>
              <tr v-for="v in [...speed.vs].reverse()" :key="v.key">
                <td>{{ vname(v) }}</td><td>{{ n0(v.top) }}</td><td>{{ n0(v.top_typical) }}</td><td>{{ n0(v.average) }}</td><td>{{ n0(v.chain400) }}</td><td>{{ n0(v.chain500) }}</td>
                <td>{{ v.to500 == null ? '–' : v.to500 + ' s' }}</td><td>{{ v.walls }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="stack">
          <div class="card">
            <h2>Version by version</h2>
            <p class="lede">Average speed to top speed, newest first.</p>
            <div v-for="v in speed.rows" :key="v.key" class="spv">
              <div class="row"><b>{{ vname(v) }}</b><span class="muted">{{ day(v.date) }}</span></div>
              <span class="rail" tabindex="0" @pointermove="showTip($event, vname(v), [[n0(v.top), 'top speed, best run'], [n0(v.average), 'average'], [n0(v.chain400), 'units, longest chain'], [v.to500 == null ? 'never' : v.to500 + ' s', 'to 500']])"
                    @focus="showTip($event, vname(v), [[n0(v.top), 'top speed, best run'], [n0(v.average), 'average']])" @pointerleave="hideTip" @blur="hideTip">
                <span class="link" :style="{ left: 100 * v.average / speed.scale + '%', width: 100 * (v.top - v.average) / speed.scale + '%' }" />
                <span class="end avg" :style="{ left: 100 * v.average / speed.scale + '%' }" />
                <span class="end top" :style="{ left: 100 * v.top / speed.scale + '%' }" />
              </span>
              <div class="spn"><span><b>{{ n0(v.average) }}</b> average</span><span><b>{{ n0(v.top) }}</b> top</span><span><b>{{ n0(v.chain400) }}</b> chain</span></div>
            </div>
            <div class="spt"><span v-for="t in [0, 0.5, 1]" :key="t" :style="{ left: 100 * t + '%' }">{{ n0(t * speed.scale) }}</span></div>
          </div>
          <div v-if="speed.long" class="card">
            <h2>Over five minutes</h2>
            <p class="note">It keeps gaining speed after the first minute: top speed <b>{{ n0(speed.long.top300) }}</b>, average <b>{{ n0(speed.long.avg300) }}</b>. Middle of 5 runs at the game's normal pace.</p>
          </div>
        </div>
      </section>

      <!-- ── where it sits ── -->
      <section v-if="strip" class="card">
        <div class="cardhead">
          <h2>Where it sits</h2>
          <button class="toggle" @click="tables.strip = !tables.strip">{{ tables.strip ? 'picture' : 'numbers' }}</button>
        </div>
        <p class="lede">The same bots on DeepFrag's duel rating, twice. Lab bots have only ever played bots, and an edge over bots shrinks against people, so the top row is the one to believe.</p>
        <div v-if="!tables.strip" class="strip">
          <div class="axis">
            <span v-for="d in strip.divisions" :key="d.name" class="div" :style="{ left: strip.x(d.from) + '%' }">{{ d.name }} from {{ n0(d.from) }}</span>
          </div>
          <div v-for="row in strip.rows" :key="row.label" class="lane">
            <div class="lanelabel"><b>{{ row.label }}</b><span>{{ row.note }}</span></div>
            <div class="track">
              <span v-for="d in strip.divisions" :key="d.name" class="cut" :style="{ left: strip.x(d.from) + '%' }" />
              <template v-for="m in row.marks" :key="row.label + m.name">
                <span v-if="m.low != null" class="span" :style="{ left: strip.x(m.low) + '%', width: (strip.x(m.high) - strip.x(m.low)) + '%' }" />
                <span class="mark" :class="m.kind" :style="{ left: strip.x(m.v) + '%' }" tabindex="0"
                      @pointermove="showTip($event, m.name, [[n0(m.v), row.label.toLowerCase() + ' (' + row.note + ')'], ...(m.low != null ? [[n0(Math.max(0, m.low)) + ' to ' + n0(m.high), 'likely range']] : [])])"
                      @focus="showTip($event, m.name, [[n0(m.v), row.label.toLowerCase()]])" @pointerleave="hideTip" @blur="hideTip" />
                <span class="tag" :class="m.kind" :style="{ left: strip.x(m.v) + '%' }">{{ m.name }} <b>{{ n0(r10(m.v)) }}</b></span>
              </template>
            </div>
          </div>
          <div class="ticks"><span v-for="t in strip.ticks" :key="t" :style="{ left: strip.x(t) + '%' }">{{ n0(t) }}</span></div>
        </div>
        <table v-else class="num">
          <thead><tr><th>Bot</th><th>Against people (estimate)</th><th>Likely range</th><th>Against bots (ceiling)</th></tr></thead>
          <tbody>
            <tr v-for="b in lab.bots" :key="b.name">
              <td>{{ b.name }}</td><td>{{ b.people ? n0(b.people.rating) : '–' }}</td>
              <td>{{ b.people ? n0(Math.max(0, b.people.low)) + ' to ' + n0(b.people.high) : '–' }}</td><td>{{ n0(b.ceiling) }}</td>
            </tr>
          </tbody>
        </table>
      </section>

      <!-- ── the search ── -->
      <section v-if="search" class="two wide">
        <div class="card">
          <div class="cardhead">
            <h2>The search, candidate by candidate</h2>
            <button class="toggle" @click="tables.run = !tables.run">{{ tables.run ? 'picture' : 'numbers' }}</button>
          </div>
          <template v-if="!tables.run">
            <div ref="plot" class="plots" tabindex="0" @keydown="plotKey" @blur="offPlot">
              <div class="plotname">Best bot's rating against bots</div>
              <svg :width="W" :height="H1" role="img" aria-label="Best bot's rating against bots after each candidate" @pointermove="onPlot" @pointerleave="offPlot">
                <g v-for="v in run.yt1" :key="'y' + v">
                  <line :x1="M.l" :x2="W - M.r" :y1="run.y1(v)" :y2="run.y1(v)" class="grid" />
                  <text :x="M.l - 8" :y="run.y1(v) + 4" class="tick" text-anchor="end">{{ n0(v) }}</text>
                </g>
                <g v-if="run.start != null">
                  <line :x1="M.l" :x2="W - M.r" :y1="run.y1(run.start)" :y2="run.y1(run.start)" class="ref" />
                  <text :x="W - M.r" :y="run.y1(run.start) + 14" class="reflabel" text-anchor="end">stock skill 10 · {{ n0(run.start) }}</text>
                </g>
                <line v-if="hover" :x1="run.x(hover.k)" :x2="run.x(hover.k)" :y1="M.t" :y2="H1 - M.b" class="cross" />
                <path :d="run.d" class="line" />
                <circle v-for="c in run.kept" :key="'k' + c.k" :cx="run.x(c.k)" :cy="run.y1(c.champion_ceiling)" r="5" class="keptdot" />
                <text v-if="run.now != null && run.h.length" :x="W - M.r" :y="run.y1(run.now) - 8" class="endlabel" text-anchor="end">{{ n0(run.now) }}</text>
              </svg>
              <div class="plotname">Each candidate's win share against the best bot of the moment</div>
              <svg :width="W" :height="H2" role="img" aria-label="Win share of every candidate" @pointermove="onPlot" @pointerleave="offPlot">
                <g v-for="v in [0, 0.25, 0.5, 0.75, 1]" :key="'w' + v">
                  <line :x1="M.l" :x2="W - M.r" :y1="run.y2(v)" :y2="run.y2(v)" class="grid" />
                  <text :x="M.l - 8" :y="run.y2(v) + 4" class="tick" text-anchor="end">{{ 100 * v }}%</text>
                </g>
                <line :x1="M.l" :x2="W - M.r" :y1="run.y2(0.5)" :y2="run.y2(0.5)" class="ref" />
                <text :x="W - M.r" :y="run.y2(0.5) - 6" class="reflabel" text-anchor="end">even · 50%</text>
                <line v-if="hover" :x1="run.x(hover.k)" :x2="run.x(hover.k)" :y1="M.t" :y2="H2 - M.b" class="cross" />
                <template v-for="c in run.h" :key="'c' + c.k">
                  <circle v-if="c.decision === 'rejected'" :cx="run.x(c.k)" :cy="run.y2(c.win_share)" r="4" class="out" />
                  <rect v-else-if="c.decision === 'not accepted'" :x="run.x(c.k) - 4.5" :y="run.y2(c.win_share) - 4.5" width="9" height="9"
                        :transform="`rotate(45 ${run.x(c.k)} ${run.y2(c.win_share)})`" class="und" />
                  <circle v-else :cx="run.x(c.k)" :cy="run.y2(c.win_share)" r="6" class="keptmark" />
                </template>
                <g v-for="k in run.xt" :key="'x' + k"><text :x="run.x(k)" :y="H2 - 6" class="tick" text-anchor="middle">{{ k }}</text></g>
              </svg>
              <div class="legend">
                <span><svg width="14" height="14"><circle cx="7" cy="7" r="5.5" class="keptmark" /></svg>kept: it beat the best bot</span>
                <span><svg width="14" height="14"><circle cx="7" cy="7" r="4" class="out" /></svg>thrown out</span>
                <span><svg width="14" height="14"><rect x="3" y="3" width="8" height="8" transform="rotate(45 7 7)" class="und" /></svg>undecided after 2,000 matches</span>
                <span class="muted">candidate number →</span>
              </div>
            </div>
          </template>
          <table v-else class="num">
            <thead><tr><th>#</th><th>Verdict</th><th>Win share</th><th>Matches</th><th>Against</th><th>Best bot after</th></tr></thead>
            <tbody>
              <tr v-for="c in [...run.h].reverse()" :key="c.k">
                <td>{{ c.k }}</td><td>{{ VERDICT[c.decision].word }}</td><td>{{ pct(c.win_share) }}</td><td>{{ n0(c.matches) }}</td><td>{{ c.against }}</td><td>{{ n0(c.champion_ceiling) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="stack">
          <div class="card kpis">
            <div><b>{{ n0(search.candidates) }}</b><span>candidates tried</span></div>
            <div><b>{{ n0(search.kept) }}</b><span>kept</span></div>
            <div><b>{{ n0(search.thrown_out) }}</b><span>thrown out</span></div>
            <div><b>{{ n0(search.undecided) }}</b><span>undecided</span></div>
            <div><b>{{ n0(search.matches) }}</b><span>matches played</span></div>
            <div><b>{{ search.hours }}</b><span>hours of play</span></div>
          </div>
          <div class="card">
            <h2>Latest verdicts</h2>
            <ul class="verdicts">
              <li v-for="c in recent" :key="c.k">
                <span class="chip" :class="VERDICT[c.decision].cls"><i>{{ VERDICT[c.decision].mark }}</i>{{ VERDICT[c.decision].word }}</span>
                <span class="k">#{{ c.k }}</span>
                <span class="w">{{ pct(c.win_share) }}</span>
                <span class="muted">in {{ n0(c.matches) }}</span>
              </li>
              <li v-if="!recent.length" class="muted">Nothing decided yet.</li>
            </ul>
          </div>
        </div>
      </section>

      <!-- ── what changed ── -->
      <section class="two">
        <div class="card">
          <div class="cardhead">
            <h2>What the best bot changed</h2>
            <button class="toggle" @click="tables.dials = !tables.dials">{{ tables.dials ? 'picture' : 'numbers' }}</button>
          </div>
          <p class="lede">The eleven dials this search may turn. Its aim is left alone.</p>
          <div v-if="!tables.dials" class="bells">
            <div v-for="d in dials" :key="d.key" class="bell" :class="{ same: !d.changed }">
              <span class="name">{{ d.words }}</span>
              <span class="rail" tabindex="0" @pointermove="showTip($event, d.words, [[d.to, 'best bot'], [d.from, 'stock skill 10'], [d.low + ' to ' + d.high, 'allowed']])"
                    @focus="showTip($event, d.words, [[d.to, 'best bot'], [d.from, 'stock skill 10']])" @pointerleave="hideTip" @blur="hideTip">
                <span v-if="d.changed" class="link" :style="{ left: Math.min(d.a, d.b) + '%', width: Math.abs(d.b - d.a) + '%' }" />
                <span class="end stock" :style="{ left: d.a + '%' }" />
                <span v-if="d.changed" class="end top" :style="{ left: d.b + '%' }" />
              </span>
              <span class="vals">{{ d.changed ? d.from + ' → ' + d.to : d.from }}</span>
            </div>
            <div class="legend"><span><i class="dot stock" />stock skill 10</span><span><i class="dot top" />best bot</span></div>
          </div>
          <table v-else class="num">
            <thead><tr><th>Dial</th><th>Stock skill 10</th><th>Best bot</th><th>Allowed</th></tr></thead>
            <tbody><tr v-for="d in dials" :key="d.key"><td>{{ d.words }}</td><td>{{ d.from }}</td><td>{{ d.to }}</td><td>{{ d.low }} to {{ d.high }}</td></tr></tbody>
          </table>
        </div>
        <div class="card">
          <div class="cardhead">
            <h2>Among human players</h2>
            <button class="toggle" @click="tables.scales = !tables.scales">{{ tables.scales ? 'picture' : 'numbers' }}</button>
          </div>
          <p class="lede">Percentile among {{ lab.humans.players }} human duelers ({{ n0(lab.humans.duels) }} duels). Measured in bot games, so read it as a guide.</p>
          <div v-if="!tables.scales" class="bells pc">
            <div v-for="s in scales" :key="s.words" class="bell" :class="{ same: s.b == null }">
              <span class="name">{{ s.words }}</span>
              <span class="rail mid" tabindex="0" @pointermove="showTip($event, s.words, [[s.b == null ? '–' : n0(s.b), 'best bot'], [n0(s.a), 'stock skill 10']])"
                    @focus="showTip($event, s.words, [[s.b == null ? '–' : n0(s.b), 'best bot'], [n0(s.a), 'stock skill 10']])" @pointerleave="hideTip" @blur="hideTip">
                <span v-if="s.b != null" class="link" :style="{ left: Math.min(s.a, s.b) + '%', width: Math.abs(s.b - s.a) + '%' }" />
                <span class="end stock" :style="{ left: s.a + '%' }" />
                <span v-if="s.b != null" class="end top" :style="{ left: s.b + '%' }" />
              </span>
              <span class="vals">{{ s.b == null ? n0(s.a) : n0(s.a) + ' → ' + n0(s.b) }}</span>
            </div>
            <div class="legend"><span><i class="dot stock" />stock skill 10</span><span><i class="dot top" />best bot</span><span class="muted">the line in the middle is the median human</span></div>
          </div>
          <table v-else class="num">
            <thead><tr><th>Scale</th><th>Stock skill 10</th><th>Best bot</th></tr></thead>
            <tbody><tr v-for="s in scales" :key="s.words"><td>{{ s.words }}</td><td>{{ n0(s.a) }}</td><td>{{ s.b == null ? '–' : n0(s.b) }}</td></tr></tbody>
          </table>
        </div>
      </section>

      <!-- ── real people ── -->
      <section class="two">
        <div class="card">
          <h2>Stock bots against real people</h2>
          <p class="lede">Ten-minute duels people played against the stock bot on our own server. This is the only place a bot has met a person, and it anchors every estimate above.</p>
          <div class="reals">
            <div v-for="r in lab.real" :key="r.bot" class="real">
              <span class="name">{{ r.bot }}</span>
              <span class="rail" tabindex="0" @pointermove="showTip($event, r.bot, [[n0(r.rating), 'plays like'], [n0(r.low) + ' to ' + n0(r.high), 'likely range'], [r.games + ' games', 'by ' + r.people + ' people'], [pct(r.bot_won, 0), 'of them won by the bot']])"
                    @focus="showTip($event, r.bot, [[n0(r.rating), 'plays like'], [n0(r.low) + ' to ' + n0(r.high), 'likely range']])" @pointerleave="hideTip" @blur="hideTip">
                <span class="span" :style="{ left: 100 * r.low / realMax + '%', width: 100 * (r.high - r.low) / realMax + '%' }" />
                <span class="end stock" :style="{ left: 100 * r.rating / realMax + '%' }" />
              </span>
              <span class="vals">{{ n0(r10(r.rating)) }}<small>{{ r.games }} games</small></span>
            </div>
            <div class="railticks"><span v-for="t in [0, 0.25, 0.5, 0.75, 1]" :key="t" :style="{ left: 100 * t + '%' }">{{ n0(t * realMax) }}</span></div>
          </div>
        </div>
        <div class="card">
          <h2>League</h2>
          <table class="num">
            <thead><tr><th>Bot</th><th>Against people</th><th>Against bots</th><th>Beats stock 10</th></tr></thead>
            <tbody>
              <tr v-for="b in [...lab.bots].sort((a, c) => (c.ceiling ?? -1e9) - (a.ceiling ?? -1e9))" :key="b.name" :class="{ me: b.name === top.name }">
                <td><i class="dot" :class="b.name === top.name ? 'top' : b.name === 'stock10' ? 'stock' : 'other'" />{{ b.name }}</td>
                <td>{{ b.people ? n0(r10(b.people.rating)) : '–' }}</td><td>{{ n0(b.ceiling) }}</td>
                <td>{{ b.vs_stock10 ? pct(b.vs_stock10.win_share) : '–' }}</td>
              </tr>
            </tbody>
          </table>
          <p class="foot">Every bot that is kept joins this table and has to be beaten by the next one.</p>
        </div>
      </section>

      <!-- ── the machine ── -->
      <section v-if="machine" class="card">
        <div class="cardhead">
          <h2>The iMac <span class="muted">{{ machine.chip }}</span></h2>
          <span class="muted">{{ machine.servers }} game servers running · {{ machine.matches_per_second }} matches a second · load {{ machine.load[0] }}
            <button class="toggle" @click="tables.machine = !tables.machine">{{ tables.machine ? 'picture' : 'numbers' }}</button></span>
        </div>
        <table v-if="tables.machine" class="num">
          <thead><tr><th>What</th><th>Now</th></tr></thead>
          <tbody>
            <tr v-for="(c, i) in machine.cores" :key="'c' + i"><td>Core {{ i + 1 }}</td><td>{{ c.toFixed(0) }}% busy</td></tr>
            <tr v-for="w in machine.who" :key="w.name"><td>{{ w.name }}</td><td>{{ w.cores.toFixed(1) }} cores</td></tr>
            <tr><td>Memory</td><td>{{ gb(machine.memory.used) }} of {{ gb(machine.memory.total) }} GB</td></tr>
            <tr><td>Disk</td><td>{{ gb(machine.disk.used) }} of {{ gb(machine.disk.total) }} GB</td></tr>
          </tbody>
        </table>
        <div v-else class="machine">
          <div class="cores">
            <div class="plotname">Each core, % busy</div>
            <div class="cols">
              <span v-for="v in [100, 50, 0]" :key="v" class="rule" :style="{ bottom: v + '%' }"><em>{{ v }}</em></span>
              <span v-for="(c, i) in machine.cores" :key="i" class="col" tabindex="0"
                    @pointermove="showTip($event, 'Core ' + (i + 1), [[c.toFixed(0) + '%', 'busy']])" @focus="showTip($event, 'Core ' + (i + 1), [[c.toFixed(0) + '%', 'busy']])"
                    @pointerleave="hideTip" @blur="hideTip">
                <span class="bar" :style="{ height: Math.max(1, c) + '%' }" />
              </span>
            </div>
            <div class="colnames"><span v-for="(c, i) in machine.cores" :key="i">{{ i + 1 }}</span></div>
          </div>
          <div class="share">
            <div class="plotname">Who is using the processor <b>{{ machine.cpu.toFixed(0) }}%</b> of {{ machine.cores.length }} cores</div>
            <div class="seg" role="img" :aria-label="who.map(w => w.name + ' ' + w.cores + ' cores').join(', ')">
              <span v-for="w in who" :key="w.name" class="part" :class="w.cls" :style="{ width: w.share + '%' }" tabindex="0"
                    @pointermove="showTip($event, w.name, [[w.cores.toFixed(1) + ' cores', w.share.toFixed(0) + '% of the machine']])"
                    @focus="showTip($event, w.name, [[w.cores.toFixed(1) + ' cores', '']])" @pointerleave="hideTip" @blur="hideTip">
                <em v-if="w.share > 9">{{ w.cores.toFixed(1) }}</em>
              </span>
            </div>
            <div class="legend"><span v-for="w in who" :key="w.name"><i class="sw" :class="w.cls" />{{ w.name }}</span><span class="muted">the empty part is idle</span></div>
            <div v-if="trail" class="trail">
              <div class="plotname">Processor, last {{ trail.minutes }} min</div>
              <svg :viewBox="`0 0 ${trail.w} ${trail.h}`" preserveAspectRatio="none" role="img" aria-label="Processor use over the last minutes">
                <path :d="trail.area" class="wash" /><path :d="trail.line" class="mline" vector-effect="non-scaling-stroke" />
              </svg>
            </div>
          </div>
          <div class="meters">
            <div class="plotname">Memory <b>{{ gb(machine.memory.used) }}</b> of {{ gb(machine.memory.total) }} GB</div>
            <div class="meter" :class="memory.cls"><span :style="{ width: 100 * memory.share + '%' }" /></div>
            <div class="state"><span class="chip" :class="memory.cls === 'fine' ? 'good' : memory.cls"><i>{{ memory.cls === 'fine' ? '✓' : '!' }}</i>{{ memory.word }}</span><span class="muted">apps {{ gb(machine.memory.app) }} · wired {{ gb(machine.memory.wired) }} · compressed {{ gb(machine.memory.compressed) }}</span></div>
            <div class="plotname">Disk <b>{{ gb(machine.disk.used) }}</b> of {{ gb(machine.disk.total) }} GB</div>
            <div class="meter" :class="disk.cls"><span :style="{ width: 100 * disk.share + '%' }" /></div>
            <div class="state"><span class="chip" :class="disk.cls === 'fine' ? 'good' : disk.cls"><i>{{ disk.cls === 'fine' ? '✓' : '!' }}</i>{{ disk.word }}</span></div>
          </div>
        </div>
      </section>

      <!-- ── what has been learned, what is running ── -->
      <section class="two">
        <div class="card">
          <h2>What the lab has learned</h2>
          <ul class="learned">
            <li v-for="l in lab.learned" :key="l.title">
              <div class="row"><b>{{ l.title }}</b><span class="chip" :class="l.state === 'checked' ? 'good' : 'warn'"><i>{{ l.state === 'checked' ? '✓' : '…' }}</i>{{ l.state }}</span></div>
              <p>{{ l.text }}</p>
            </li>
          </ul>
        </div>
        <div class="stack">
          <div class="card">
            <h2>What is running</h2>
            <ul class="streams">
              <li v-for="s in lab.streams" :key="s.name">
                <div class="row"><b>{{ s.name }}</b><span class="chip" :class="s.state === 'running' ? 'good' : 'mute'"><i>{{ s.state === 'running' ? '●' : '■' }}</i>{{ s.state }}</span></div>
                <p>{{ s.text }}</p>
              </li>
            </ul>
          </div>
          <div class="card">
            <h2>Checks</h2>
            <ul class="checks">
              <li v-for="c in lab.checks" :key="c.gate">
                <span class="chip" :class="c.state === 'passed' ? 'good' : c.state === 'failed' ? 'bad' : 'mute'"><i>{{ c.state === 'passed' ? '✓' : c.state === 'failed' ? '×' : '…' }}</i>{{ c.state }}</span>
                <span>{{ c.title }}</span>
              </li>
            </ul>
          </div>
        </div>
      </section>
      <p class="foot closing">Only results are shown here. The lab's code and its bots stay on the iMac.</p>
    </template>

    <div v-show="tip.on" class="tip" :style="{ left: tip.x + 'px', top: tip.y + 'px' }">
      <div class="tiphead">{{ tip.head }}</div>
      <div v-for="(r, i) in tip.rows" :key="i" class="tiprow"><b>{{ r[0] }}</b><span>{{ r[1] }}</span></div>
    </div>
  </div>
</template>

<style scoped>
.lab {
  --top: var(--accent);            /* the lab's best bot */
  --stock: #8a7d6c;                /* the stock skill-10 bot it started from */
  --other: #5d5346;
  --machine: #338ced;
  --c1: #338ced; --c2: #00a888; --c3: #9887ef; --c4: #e24d8b; --c5: #6f6457;
  --good: #0aac23; --warn: #fbb315; --bad: #dc3c3d;
  --grid: var(--border); --rule: var(--border-2);
  position: relative; max-width: 1180px; margin: 0 auto; padding: 28px 20px 80px;
}
.head { display: flex; align-items: flex-start; justify-content: space-between; gap: 14px; margin-bottom: 18px; flex-wrap: wrap; }
h1 { font-size: 24px; font-weight: 900; margin: 0; }
h2 { font-size: 15px; font-weight: 800; margin: 0; }
.sub { color: var(--fg-3); font-size: 13px; margin: 4px 0 0; }
.muted { color: var(--fg-3); font-weight: 400; }
.pad { padding: 60px 0; text-align: center; }
code { background: var(--panel-2); border: 1px solid var(--border); border-radius: 5px; padding: 1px 6px; font-family: 'JetBrains Mono', monospace; font-size: 12px; }
.fresh { display: flex; align-items: center; gap: 10px; font-size: 12px; padding-top: 6px; }

.card { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; margin-bottom: 14px; min-width: 0; }
.cardhead { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.lede { color: var(--fg-3); font-size: 12.5px; margin: 4px 0 12px; max-width: 78ch; }
.foot { color: var(--fg-3); font-size: 12px; margin: 10px 0 0; }
.foot.closing { text-align: center; margin-top: 18px; }
.toggle { background: none; border: 1px solid var(--border-2); color: var(--fg-3); border-radius: 6px; font-size: 11px; padding: 2px 8px; cursor: pointer; }
.toggle:hover, .toggle:focus-visible { color: var(--fg); border-color: var(--fg-3); }
.two { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; align-items: start; }
.two.wide { grid-template-columns: minmax(0, 2.1fr) minmax(0, 1fr); }
.two > .card, .stack > .card { margin-bottom: 14px; }
.stack { min-width: 0; }

.chip { display: inline-flex; align-items: center; gap: 5px; border-radius: 999px; padding: 2px 9px 2px 7px; font-size: 11.5px; font-weight: 700;
  border: 1px solid var(--border-2); color: var(--fg-2); white-space: nowrap; }
.chip i { font-style: normal; font-size: 10px; }
.chip.good i { color: var(--good); } .chip.warn i { color: var(--warn); } .chip.bad i { color: var(--bad); } .chip.mute i { color: var(--fg-3); }
.chip.good { border-color: color-mix(in srgb, var(--good) 45%, var(--border)); }
.chip.warn { border-color: color-mix(in srgb, var(--warn) 45%, var(--border)); }
.chip.bad { border-color: color-mix(in srgb, var(--bad) 55%, var(--border)); }
.dot, .sw { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 6px; background: var(--other); }
.dot.top { background: var(--top); } .dot.stock { background: var(--stock); }
.sw { border-radius: 2px; } .sw.c1 { background: var(--c1); } .sw.c2 { background: var(--c2); } .sw.c3 { background: var(--c3); } .sw.c4 { background: var(--c4); } .sw.c5 { background: var(--c5); }
.legend { display: flex; flex-wrap: wrap; gap: 6px 16px; font-size: 12px; color: var(--fg-2); margin-top: 10px; align-items: center; }
.legend span { display: inline-flex; align-items: center; gap: 2px; } .legend svg { margin-right: 4px; }
.plotname { font-size: 12px; color: var(--fg-3); margin: 2px 0 6px; } .plotname b { color: var(--fg); font-weight: 800; }

/* headline */
.hero { display: grid; grid-template-columns: minmax(0, 1.7fr) repeat(3, minmax(0, 1fr)); gap: 14px; }
.hero .card { margin-bottom: 14px; }
.label { font-size: 12px; color: var(--fg-3); }
.lead .who { font-size: 15px; font-weight: 800; margin-top: 2px; display: flex; align-items: center; }
.figure { display: flex; align-items: flex-end; gap: 12px; margin-top: 6px; }
.figure .num { font-size: 60px; line-height: 0.95; font-weight: 900; letter-spacing: -0.02em; }
.figure .unit { font-size: 12.5px; color: var(--fg-3); padding-bottom: 5px; } .figure .unit b { color: var(--fg-2); }
.range { font-size: 13px; color: var(--fg-2); margin-top: 8px; } .range b { color: var(--fg); }
.note { font-size: 12.5px; color: var(--fg-2); margin: 8px 0 0; }
.how { margin-top: 10px; font-size: 12.5px; color: var(--fg-3); } .how summary { cursor: pointer; } .how p { margin: 6px 0 0; max-width: 60ch; color: var(--fg-2); }
.tile .value { font-size: 30px; font-weight: 900; line-height: 1.1; margin-top: 6px; }
.tile .value.small { font-size: 16px; margin-top: 10px; }
.tile .hint { font-size: 12px; color: var(--fg-3); margin-top: 8px; }

/* how fast it hops */
.spd { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin: 4px 0 16px; }
.spd b { display: block; font-size: 30px; font-weight: 900; line-height: 1.1; white-space: nowrap; } .spd span { font-size: 12px; color: var(--fg-3); }
.sband { fill: var(--top); opacity: 0.14; }
.line.was { stroke: color-mix(in srgb, var(--top) 45%, var(--panel)); stroke-dasharray: 5 4; }
.skey { display: inline-block; width: 18px; height: 2px; margin-right: 6px; background: var(--top); }
.skey.wide { height: 10px; border-radius: 3px; opacity: 0.25; } .skey.was { height: 0; background: none; border-top: 2px dashed color-mix(in srgb, var(--top) 45%, var(--panel)); }
.spv { padding: 8px 0 10px; border-top: 1px solid var(--border); } .spv:first-of-type { border-top: 0; padding-top: 0; }
.spv .row { font-size: 12px; } .spv .rail { display: block; margin: 2px 5px; }
.end.avg { background: var(--panel); border: 2px solid var(--top); }
.spn { display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: 12px; color: var(--fg-3); font-variant-numeric: tabular-nums; } .spn b { color: var(--fg); }
.spt { position: relative; height: 16px; margin: 0 5px; border-top: 1px solid var(--rule); }
.spt span { position: absolute; transform: translateX(-50%); top: 3px; font-size: 10.5px; color: var(--fg-3); font-family: 'JetBrains Mono', monospace; }
.spt span:first-child { transform: none; } .spt span:last-child { transform: translateX(-100%); }

/* the rating strips */
.strip { position: relative; padding: 18px 8px 4px 0; }
.axis { position: relative; height: 16px; margin-left: 150px; }
.axis .div { position: absolute; transform: translateX(4px); font-size: 10.5px; color: var(--fg-3); white-space: nowrap; }
.lane { display: grid; grid-template-columns: 150px 1fr; align-items: center; min-height: 112px; }
.lanelabel b { display: block; font-size: 13px; } .lanelabel span { font-size: 11.5px; color: var(--fg-3); }
.track { position: relative; height: 112px; }
.track::before { content: ''; position: absolute; left: 0; right: 0; top: 50%; height: 1px; background: var(--rule); }
.cut { position: absolute; top: 0; bottom: 0; width: 1px; background: var(--grid); }
.span { position: absolute; top: calc(50% - 2px); height: 4px; border-radius: 2px; background: color-mix(in srgb, var(--top) 38%, transparent); }
.mark { position: absolute; top: 50%; width: 12px; height: 12px; margin: -6px 0 0 -6px; border-radius: 50%; background: var(--other);
  box-shadow: 0 0 0 2px var(--panel); cursor: default; outline: none; }
.mark::after { content: ''; position: absolute; inset: -9px; }
.mark.top { background: var(--top); width: 16px; height: 16px; margin: -8px 0 0 -8px; z-index: 2; }
.mark.stock { background: var(--stock); } .mark.person { background: var(--fg); width: 9px; height: 9px; margin: -4.5px 0 0 -4.5px; }
.mark:focus-visible { box-shadow: 0 0 0 2px var(--panel), 0 0 0 4px var(--fg-3); }
.tag { position: absolute; top: calc(50% + 14px); transform: translateX(-50%); font-size: 11.5px; color: var(--fg-3); white-space: nowrap; }
.tag b { color: var(--fg-2); font-weight: 700; font-variant-numeric: tabular-nums; }
.tag.top { top: calc(50% - 34px); color: var(--fg); font-weight: 700; } .tag.top b { color: var(--fg); }
.tag.other { top: calc(50% + 30px); }
.tag.person { top: calc(50% + 46px); }
.ticks { position: relative; height: 16px; margin-left: 150px; border-top: 1px solid var(--rule); }
.ticks span { position: absolute; transform: translateX(-50%); top: 3px; font-size: 10.5px; color: var(--fg-3); font-family: 'JetBrains Mono', monospace; }

/* the search */
.plots { outline: none; } .plots:focus-visible { box-shadow: 0 0 0 2px var(--fg-3); border-radius: 8px; }
.plots svg { display: block; touch-action: pan-y; }
.grid { stroke: var(--grid); stroke-width: 1; }
.tick { fill: var(--fg-3); font-size: 10.5px; font-family: 'JetBrains Mono', monospace; }
.ref { stroke: var(--fg-3); stroke-width: 1.5; stroke-dasharray: 6 4; }
.reflabel { fill: var(--fg-3); font-size: 11px; }
.cross { stroke: var(--fg-3); stroke-width: 1; }
.line { fill: none; stroke: var(--top); stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
.keptdot { fill: var(--top); stroke: var(--panel); stroke-width: 2; }
.endlabel { fill: var(--fg); font-size: 12px; font-weight: 800; }
.out { fill: var(--stock); stroke: var(--panel); stroke-width: 2; }
.und { fill: var(--warn); stroke: var(--panel); stroke-width: 2; }
.keptmark { fill: var(--good); stroke: var(--panel); stroke-width: 2; }
.kpis { display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px 10px; }
.kpis b { display: block; font-size: 22px; font-weight: 900; line-height: 1.1; } .kpis span { font-size: 11.5px; color: var(--fg-3); }
.verdicts { list-style: none; margin: 10px 0 0; padding: 0; }
.verdicts li { display: grid; grid-template-columns: 104px 44px 54px 1fr; gap: 8px; align-items: center; font-size: 12.5px; padding: 4px 0; font-variant-numeric: tabular-nums; }
.verdicts .k { color: var(--fg-3); } .verdicts .w { font-weight: 700; }

/* dumbbells */
.bells .bell, .real { display: grid; grid-template-columns: minmax(0, 13.5em) 1fr 6.5em; gap: 10px; align-items: center; min-height: 26px; font-size: 12.5px; }
.bell .name, .real .name { color: var(--fg-2); overflow-wrap: anywhere; }
.bell.same .name, .bell.same .vals { color: var(--fg-3); }
.rail { position: relative; height: 22px; outline: none; }
.rail::before { content: ''; position: absolute; left: 0; right: 0; top: 50%; height: 1px; background: var(--grid); }
.rail.mid::after { content: ''; position: absolute; left: 50%; top: 3px; bottom: 3px; width: 1px; background: var(--rule); }
.rail:focus-visible { box-shadow: 0 0 0 2px var(--fg-3); border-radius: 4px; }
.link { position: absolute; top: calc(50% - 1px); height: 2px; background: color-mix(in srgb, var(--top) 55%, transparent); }
.end { position: absolute; top: 50%; width: 10px; height: 10px; margin: -5px 0 0 -5px; border-radius: 50%; box-shadow: 0 0 0 2px var(--panel); }
.end.stock { background: var(--stock); } .end.top { background: var(--top); z-index: 1; }
.vals { text-align: right; color: var(--fg); font-variant-numeric: tabular-nums; white-space: nowrap; }
.vals small { display: block; color: var(--fg-3); font-size: 10.5px; }
.reals { position: relative; }
.real { grid-template-columns: minmax(0, 13.5em) 1fr 5em; min-height: 40px; }
.real .span { background: color-mix(in srgb, var(--stock) 45%, transparent); }
.railticks { position: relative; height: 16px; margin: 2px calc(5em + 10px) 0 calc(13.5em + 10px); border-top: 1px solid var(--rule); }
.railticks span { position: absolute; transform: translateX(-50%); top: 3px; font-size: 10.5px; color: var(--fg-3); font-family: 'JetBrains Mono', monospace; }

/* tables */
table.num { width: 100%; border-collapse: collapse; font-size: 12.5px; margin-top: 8px; }
table.num th { text-align: left; color: var(--fg-3); font-weight: 600; padding: 6px 8px 6px 0; border-bottom: 1px solid var(--border-2); }
table.num td { padding: 6px 8px 6px 0; border-bottom: 1px solid var(--border); font-variant-numeric: tabular-nums; }
table.num tr.me td { font-weight: 800; }
table.num td:first-child { white-space: nowrap; }

/* the machine */
.machine { display: grid; grid-template-columns: minmax(0, 1.25fr) minmax(0, 1.35fr) minmax(0, 1fr); gap: 26px; margin-top: 12px; }
.cols { position: relative; height: 150px; display: flex; align-items: flex-end; gap: 2px; padding-left: 26px; }
.rule { position: absolute; left: 26px; right: 0; height: 1px; background: var(--grid); }
.rule em { position: absolute; left: -26px; top: -7px; font-style: normal; font-size: 10.5px; color: var(--fg-3); font-family: 'JetBrains Mono', monospace; }
.col { position: relative; flex: 1 1 0; height: 100%; display: flex; align-items: flex-end; justify-content: center; outline: none; }
.col .bar { width: 100%; max-width: 24px; background: var(--machine); border-radius: 4px 4px 0 0; transition: height 0.6s ease; }
.col:hover .bar, .col:focus-visible .bar { filter: brightness(1.25); }
.colnames { display: flex; gap: 2px; padding-left: 26px; margin-top: 4px; }
.colnames span { flex: 1 1 0; text-align: center; font-size: 10.5px; color: var(--fg-3); font-family: 'JetBrains Mono', monospace; }
.seg { display: flex; gap: 2px; height: 28px; background: var(--panel-2); border-radius: 4px; overflow: hidden; }
.part { display: flex; align-items: center; border-radius: 4px; min-width: 0; outline: none; transition: width 0.6s ease; }
.part.c1 { background: var(--c1); } .part.c2 { background: var(--c2); } .part.c3 { background: var(--c3); } .part.c4 { background: var(--c4); } .part.c5 { background: var(--c5); }
.part em { font-style: normal; font-size: 11.5px; font-weight: 800; color: #fff; padding-left: 7px; }
.part:hover, .part:focus-visible { filter: brightness(1.2); }
.trail { margin-top: 14px; } .trail svg { width: 100%; height: 56px; display: block; }
.wash { fill: var(--machine); opacity: 0.1; } .mline { fill: none; stroke: var(--machine); stroke-width: 2; stroke-linejoin: round; }
.meter { height: 8px; border-radius: 4px; background: color-mix(in srgb, var(--machine) 20%, var(--panel)); overflow: hidden; }
.meter span { display: block; height: 100%; border-radius: 4px; background: var(--machine); transition: width 0.6s ease; }
.meter.warn { background: color-mix(in srgb, var(--warn) 20%, var(--panel)); } .meter.warn span { background: var(--warn); }
.meter.bad { background: color-mix(in srgb, var(--bad) 25%, var(--panel)); } .meter.bad span { background: var(--bad); }
.state { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 11.5px; margin: 6px 0 14px; }

/* learned, running, checks */
.learned, .streams, .checks { list-style: none; margin: 10px 0 0; padding: 0; }
.learned li, .streams li { padding: 9px 0; border-top: 1px solid var(--border); } .learned li:first-child, .streams li:first-child { border-top: 0; padding-top: 0; }
.row { display: flex; align-items: center; justify-content: space-between; gap: 10px; } .row b { font-size: 13px; }
.learned p, .streams p { margin: 4px 0 0; font-size: 12.5px; color: var(--fg-2); }
.checks li { display: flex; align-items: center; gap: 10px; font-size: 12.5px; padding: 4px 0; color: var(--fg-2); }

.tip { position: absolute; z-index: 20; transform: translate(-50%, calc(-100% - 14px)); pointer-events: none; min-width: 150px; max-width: 260px;
  background: var(--panel-3); border: 1px solid var(--border-2); border-radius: 8px; padding: 8px 10px; box-shadow: 0 8px 24px rgba(0, 0, 0, 0.5); }
.tiphead { font-size: 11.5px; color: var(--fg-3); margin-bottom: 3px; }
.tiprow { display: flex; align-items: baseline; gap: 6px; font-size: 12px; } .tiprow b { font-size: 13px; color: var(--fg); } .tiprow span { color: var(--fg-3); }

@media (max-width: 980px) {
  .hero { grid-template-columns: 1fr 1fr; } .hero .lead { grid-column: 1 / -1; }
  .two, .two.wide { grid-template-columns: 1fr; } .machine { grid-template-columns: 1fr; }
}
@media (max-width: 560px) {
  .spd { grid-template-columns: 1fr 1fr; }
  .lane { grid-template-columns: 1fr; } .axis, .ticks { margin-left: 0; }
  .bells .bell, .real { grid-template-columns: 1fr 7.5em; } .bell .name, .real .name { grid-column: 1 / -1; }
  .railticks { margin-left: 0; margin-right: calc(7.5em + 10px); }
}
</style>
