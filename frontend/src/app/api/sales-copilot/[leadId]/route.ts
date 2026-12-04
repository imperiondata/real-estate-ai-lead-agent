import { cookies } from 'next/headers'
import { NextResponse } from 'next/server'

// Server-side only. The page fetches this same-origin route, never the backend
// URL directly, so the HttpOnly jwt cookie is not dropped cross-origin.
const BACKEND_URL = process.env.BACKEND_URL || process.env.NEXT_PUBLIC_API_URL

type LeadRow = {
  id: number
  name?: string | null
  phone?: string | null
  location?: string | null
  budget?: string | null
  property_type?: string | null
  intent?: string | null
  visit_date?: string | null
  lead_temperature?: string | null
  conversion_probability?: number | null
  funnel_stage?: string | null
  assigned_agent?: string | null
}

type LeadsPayload = {
  profile?: { key?: string; version?: number }
  card_fields?: string[]
  stages?: { key: string; label: string; position: number }[]
  leads?: LeadRow[]
}

type TimelinePayload = {
  events?: {
    event_id?: string
    event_type?: string
    timestamp?: string
    source?: string
    payload?: { action_type?: string; agent_type?: string }
  }[]
}

export async function GET(
  _request: Request,
  { params }: { params: Promise<{ leadId: string }> },
) {
  const { leadId } = await params
  if (!/^[0-9]+$/.test(leadId)) {
    return NextResponse.json({ error: 'Invalid lead id.' }, { status: 400 })
  }
  if (!BACKEND_URL) {
    return NextResponse.json({ error: 'Backend is not configured.' }, { status: 503 })
  }

  const cookieStore = await cookies()
  const token = cookieStore.get('jwt')?.value
  if (!token) {
    return NextResponse.json({ error: 'Not authenticated.' }, { status: 401 })
  }

  const headers = { Authorization: `Bearer ${token}` }
  try {
    const [leadsRes, timelineRes] = await Promise.all([
      fetch(`${BACKEND_URL}/api/v1/leads`, { headers, cache: 'no-store' }),
      fetch(`${BACKEND_URL}/api/v1/events/leads/${leadId}/timeline`, {
        headers: { Cookie: `jwt=${token}` },
        cache: 'no-store',
      }),
    ])

    if (leadsRes.status === 401 || timelineRes.status === 401) {
      return NextResponse.json({ error: 'Not authenticated.' }, { status: 401 })
    }
    if (!leadsRes.ok) {
      return NextResponse.json({ error: 'Lead read failed.' }, { status: leadsRes.status })
    }

    const listing = (await leadsRes.json()) as LeadsPayload
    const lead = (listing.leads ?? []).find((row) => row.id === Number(leadId))
    if (!lead) {
      return NextResponse.json({ error: 'Lead not found.' }, { status: 404 })
    }

    const timeline = timelineRes.ok
      ? ((await timelineRes.json()) as TimelinePayload)
      : { events: [] }

    return NextResponse.json({
      profile: listing.profile ?? null,
      card_fields: listing.card_fields ?? [],
      stages: listing.stages ?? [],
      lead,
      events: timeline.events ?? [],
    })
  } catch {
    return NextResponse.json({ error: 'Backend unreachable.' }, { status: 502 })
  }
}
