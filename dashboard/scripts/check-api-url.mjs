const raw = process.env.VITE_API_URL ?? ''
const url = URL.canParse(raw) ? new URL(raw) : null

if (url?.protocol !== 'https:' || raw !== url.origin) {
  console.error(
    `VITE_API_URL must be an https origin with no path or trailing slash, ` +
      `e.g. https://web-production-4c591.up.railway.app (got "${raw}"). ` +
      `Set it for this Vercel environment; see dashboard/README.md.`,
  )
  process.exit(1)
}
