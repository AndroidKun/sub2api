/**
 * Public attribution tracking API
 * Records visitor attribution from AI directory listings
 */

export interface TrackVisitRequest {
  ref_code: string
  utm_source?: string
  utm_medium?: string
  landing_url?: string
  user_agent?: string
  referer?: string
}

/**
 * Track a visitor's landing from a referral source (public endpoint, no auth).
 * Uses fetch directly — the endpoint lives at /api/track/referral, outside the
 * /api/v1 prefix that apiClient uses.
 */
export async function trackVisit(request: TrackVisitRequest): Promise<{ ok: boolean; deduplicated?: boolean }> {
  try {
    const res = await fetch('/api/track/referral', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ref_code: request.ref_code,
        utm_source: request.utm_source || '',
        utm_medium: request.utm_medium || '',
        landing_url: request.landing_url || window.location.href,
        user_agent: request.user_agent || navigator.userAgent,
        referer: request.referer || document.referrer
      })
    })
    if (!res.ok) return { ok: false }
    return await res.json()
  } catch {
    return { ok: false }
  }
}

/**
 * Store attribution parameters in sessionStorage for use during registration.
 */
export function saveAttribution(ref: string, utmSource?: string, utmMedium?: string): void {
  sessionStorage.setItem('attribution', JSON.stringify({
    ref,
    utm_source: utmSource || '',
    utm_medium: utmMedium || ''
  }))
}

/**
 * Retrieve stored attribution parameters.
 */
export function loadAttribution(): { ref: string; utm_source: string; utm_medium: string } | null {
  const stored = sessionStorage.getItem('attribution')
  if (!stored) return null
  try {
    return JSON.parse(stored)
  } catch {
    return null
  }
}

/**
 * Clear attribution data from sessionStorage after successful registration.
 */
export function clearAttribution(): void {
  sessionStorage.removeItem('attribution')
}
