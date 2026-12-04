import { authenticatedFetch } from './api'

export interface ChatFrame {
  event: string
  data: Record<string, unknown>
}

// fetch keeps the bearer token out of URLs and supports explicit cancellation.
export async function streamChat(question: string, requestId: string, signal: AbortSignal,
  receive: (frame: ChatFrame) => void, conversationId?: string): Promise<void> {
  const response = await authenticatedFetch('/chat', {
    method: 'POST', signal, headers: { 'Idempotency-Key': requestId },
    body: JSON.stringify({ question, client_request_id: requestId, conversation_id: conversationId }),
  })
  if (!response.body || !response.headers.get('content-type')?.includes('text/event-stream')) {
    throw new Error('问答响应格式无效')
  }
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = '', meta = false, terminal = false
  try {
    while (true) {
      const { value, done } = await reader.read()
      buffer += decoder.decode(value, { stream: !done }).replace(/\r\n/g, '\n')
      let boundary: number
      while ((boundary = buffer.indexOf('\n\n')) >= 0) {
        const block = buffer.slice(0, boundary)
        buffer = buffer.slice(boundary + 2)
        const lines = block.split('\n')
        const event = lines.find(line => line.startsWith('event:'))?.slice(6).trim()
        const data = lines.filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n')
        if (!event || !data) continue
        if (terminal || (event === 'meta' && meta) || (event !== 'meta' && !meta)) throw new Error('问答事件顺序无效')
        if (event === 'meta') meta = true
        if (event === 'done' || event === 'error') terminal = true
        receive({ event, data: JSON.parse(data) })
      }
      if (done) break
    }
    if (!terminal) throw new Error('连接已中断，回答未完成；可以重试本轮请求')
  } finally {
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}
