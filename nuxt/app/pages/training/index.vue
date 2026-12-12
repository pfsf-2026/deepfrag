<script setup>
// /training — short link to the personal training page. A signed-in player with a linked
// profile goes straight to /coach/player/{id}/training; everyone else can sign in or search.
const { user, ready, loggedIn, login } = useAuth()
watch([ready, () => user.value?.canonical_id], ([r, cid]) => {
  if (r && cid) navigateTo(`/coach/player/${encodeURIComponent(cid)}/training`, { replace: true })
}, { immediate: true })

const q = ref('')
const hits = ref([])
let timer = null
watch(q, v => {
  clearTimeout(timer)
  const s = (v || '').trim()
  if (s.length < 2) { hits.value = []; return }
  timer = setTimeout(async () => {
    try { const r = await $fetch('/api/search', { params: { q: s, limit: 10 } }); hits.value = r.results || [] } catch { hits.value = [] }
  }, 200)
})
useSeoMeta({ title: 'Training · DeepFrag', description: 'Your movement, aim, strategy and tactics numbers by day, next to players near your rating, with one thing to work on.' })
</script>

<template>
  <div class="page">
    <h1>Training</h1>
    <p class="lede">Your movement, aim, strategy and tactics numbers by day, next to players near your rating. One thing to work on, and a daily session to check off.</p>
    <button v-if="ready && !loggedIn" class="btn" @click="login">Sign in with Discord</button>
    <p v-else-if="ready && loggedIn && !user?.canonical_id" class="note">You are signed in, but no player is linked to your account yet. Open your player page and claim it, then come back here.</p>
    <p v-else-if="!ready" class="note">Checking your sign-in…</p>
    <label class="lbl" for="tr-q">Or open any player's training page</label>
    <input id="tr-q" v-model="q" class="q" type="search" placeholder="Search a player…" autocomplete="off" spellcheck="false">
    <ul v-if="hits.length" class="hits">
      <li v-for="h in hits" :key="h.canonical_id">
        <NuxtLink :to="`/coach/player/${encodeURIComponent(h.canonical_id)}/training`" class="hit"><span>{{ h.display }}</span><span class="hm">{{ h.matches }} games</span></NuxtLink>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.page { max-width: 720px; margin: 0 auto; padding: 32px 16px 90px; }
h1 { font-size: clamp(28px, 6vw, 40px); font-weight: 900; margin: 0 0 8px; }
.lede { color: var(--fg-2); font-size: 16px; line-height: 1.5; margin: 0 0 18px; }
.btn { background: var(--accent); color: #111; border: 0; border-radius: 8px; padding: 10px 16px; font-weight: 800; cursor: pointer; }
.note { color: var(--fg-2); }
.lbl { display: block; margin: 24px 0 6px; font-size: 12px; text-transform: uppercase; letter-spacing: .06em; color: var(--fg-3); font-weight: 700; }
.q { width: 100%; box-sizing: border-box; background: var(--p2, var(--panel-2)); color: var(--fg); border: 1px solid var(--b, var(--border)); border-radius: 8px; padding: 10px 12px; font-size: 15px; }
.hits { list-style: none; margin: 8px 0 0; padding: 0; }
.hit { display: flex; justify-content: space-between; padding: 9px 12px; border-bottom: 1px solid var(--b, var(--border)); color: var(--fg); text-decoration: none; }
.hit:hover { color: var(--accent); }
.hm { color: var(--fg-3); font-size: 13px; }
</style>
