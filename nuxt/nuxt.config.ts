// https://nuxt.com/docs/api/configuration/nuxt-config
import { readFileSync, existsSync } from 'node:fs'
import { resolve } from 'node:path'

// Read the player index at build time and emit a /p/[id] prerender route per player
// so `nuxi generate` produces a static HTML shell for each profile.
// ALWAYS emits /p/_fallback — a bare shell the _redirects rule
// (/p/* -> /p/_fallback 200) serves for any profile NOT prerendered (a new
// player, or a CI build where the index fetch failed). The shell hydrates
// client-side from the URL, so profiles never hard-404. Safety net that turns
// "prerender produced nothing" from an outage into graceful SPA mode.
// The CI build command is `npm run generate`, which fetches a fresh
// public/profiles/index.json BEFORE this runs (index.json is gitignored, so a
// plain `nuxi generate` in CI would otherwise see no players → 0 profiles).
function loadPrerenderRoutes(): string[] {
  const idxPath = resolve(process.cwd(), 'public/profiles/index.json')
  const always = ['/p/_fallback']
  if (!existsSync(idxPath)) return always
  const idx = JSON.parse(readFileSync(idxPath, 'utf8'))
  // Only the main profile page gets prerendered — the deep-dive routes
  // (/p/[id]/maps, etc.) all hydrate from the same profile.json client-side
  // and don't need a per-player HTML shell. Halves the build + deploy time.
  return [...always, ...(idx.players || []).map((p: any) => `/p/${p.canonical_id}`)]
}

export default defineNuxtConfig({
  modules: [
    '@nuxt/eslint',
    '@nuxt/ui'
  ],

  // Runtime config exposed to the client. Default = live Cloud Run API for
  // prerender, local dev, and prod. The legacy static-JSON fallback (set
  // apiBase: '') is dead — all data lives in Postgres now and the rate.py
  // run is what updates it. NUXT_PUBLIC_API_BASE env override still works
  // if we ever need to point a deploy at a staging API.
  runtimeConfig: {
    public: {
      apiBase: 'https://deepfrag-api-751658372467.us-central1.run.app'
    }
  },

  devtools: {
    enabled: true
  },

  css: ['~/assets/css/main.css'],

  routeRules: {
    '/': { prerender: true },
    '/players': { prerender: true },
    '/map': { prerender: true },
    '/p/*': { prerender: true },
    // Deep-dive sub-routes hydrate from the same JSON — leave them as SPA-only.
    '/p/*/**': { prerender: false, ssr: false },
    // Map rankings: prerender the index, leave per-map pages as SPA
    // (the _redirects file falls back to /rankings/maps for any /rankings/maps/*).
    '/rankings/maps': { prerender: true },
    '/rankings/maps/**': { prerender: false, ssr: false },
    // First-spawn training: prerender the landing/index (it's the SPA shell that
    // /training/first-spawn/* falls back to), per-map replay pages are SPA-only.
    // /training: short link that sends a signed-in player to /coach/player/{id}/training.
    '/training': { prerender: true },
    '/training/first-spawn': { prerender: true },
    '/training/first-spawn/**': { prerender: false, ssr: false },
    // Auth callback (client-only: reads ?token); prerender the shell so /auth serves.
    '/auth': { prerender: true },
    // Sign-in link landing (client-only: reads #t=<token>); prerender the shell so it serves.
    '/login/link': { prerender: true, ssr: false },
    // Ladder: prerender the shell; standings hydrate client-side from /api/ladder
    // (live data, captain-auth gated actions) so it's never stale at the edge.
    '/ladder': { prerender: true, ssr: false },
    '/ladder/admin': { prerender: true, ssr: false },
    // Bot lab dashboard: open to anyone with the link, linked from nowhere; drawn in the browser from what the lab posts.
    '/botlab': { prerender: true, ssr: false },
    '/ladder/stats': { prerender: true, ssr: false },
    // Level explainer: static shell, definitions + live medians hydrate from /api/coaching/fours/levels.
    '/levels': { prerender: true },
    '/coach': { prerender: true },
    // a player's coach page is SPA-only. _redirects serves /coach/p/_fallback/ (a prerendered
    // SPA shell with no payload path, so the router takes the URL) for every /coach/p/*.
    // NOT 200.html: Cloudflare Pages turns a .html rewrite target into a redirect to /200.
    '/coach/p/**': { prerender: false, ssr: false },
    '/coach/p/_fallback': { prerender: true, ssr: false },
    '/coach/player/**': { prerender: false, ssr: false },
    '/coach/player/_fallback': { prerender: true, ssr: false },
    // public Game Report share links (/r/{gid}/{player}): SPA-only, served by the coach shell via _redirects
    '/r/**': { prerender: false, ssr: false },
    // Cockpit (second screen) and OBS overlays: SPA-only, served by prerendered shells via _redirects.
    '/cockpit/**': { prerender: false, ssr: false },
    '/cockpit/_fallback': { prerender: true, ssr: false },
    '/overlay/**': { prerender: false, ssr: false },
    '/overlay/player/_fallback': { prerender: true, ssr: false },
    '/overlay/matchup': { prerender: true, ssr: false },
    '/glossary': { prerender: true },
    // per-map quad playbooks (static content + corpus numbers baked into useQuadPlaybook.ts)
    '/coach/quad/**': { prerender: true },
    // map overviews: static pages built from mapOverview.json / mapRoutes.json / travelTimes.json
    '/maps': { prerender: true },
    '/maps/**': { prerender: true },
    '/servers': { prerender: true },
    '/stats': { prerender: true },
    '/h2h': { prerender: true },
    '/admin': { prerender: true }
  },

  nitro: {
    // Local dev: the app fetches /api/... relative (in prod a Pages Function proxies it
    // to Cloud Run); point the dev server at the live API the same way.
    devProxy: {
      '/api': { target: 'https://deepfrag-api-751658372467.us-central1.run.app/api', changeOrigin: true }
    },
    prerender: {
      routes: [...loadPrerenderRoutes(), '/coach/p/_fallback', '/coach/player/_fallback', '/training', '/coach/quad/dm3', '/coach/quad/dm2', '/coach/quad/e1m2', '/coach/quad/schloss', '/maps', '/maps/dm3', '/maps/dm2', '/maps/e1m2', '/maps/schloss'],
      // crawlLinks would otherwise follow NuxtLinks to /p/[id]/maps and
      // re-prerender them, defeating the point of dropping them above.
      crawlLinks: false
    }
  },

  compatibilityDate: '2025-01-15',

  eslint: {
    config: {
      stylistic: {
        commaDangle: 'never',
        braceStyle: '1tbs'
      }
    }
  }
})
