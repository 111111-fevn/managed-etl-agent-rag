import { api } from './api'

// One event per authenticated workspace entry/reload. Retries retain the same UUID.
export async function recordWorkspaceVisit(userId: string): Promise<void> {
  const key = `knowledge-visits:${userId}`
  const pending: string[] = JSON.parse(sessionStorage.getItem(key) || '[]')
  pending.push(crypto.randomUUID())
  sessionStorage.setItem(key, JSON.stringify(pending))
  for (const eventId of [...pending]) {
    await api('/analytics/visits', { method: 'POST', body: JSON.stringify({ event_id: eventId }) })
    pending.splice(pending.indexOf(eventId), 1)
    sessionStorage.setItem(key, JSON.stringify(pending))
  }
}
