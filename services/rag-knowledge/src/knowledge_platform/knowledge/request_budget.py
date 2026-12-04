"""Bound command bodies before multipart parsing can spool an oversized file."""
from uuid import uuid4

from starlette.responses import JSONResponse


class KnowledgeRequestBudget:
    def __init__(self, app, *, settings):
        self.app = app
        # Multipart headers and finite JSON ACL metadata have a small separate allowance.
        self.single_limit = settings.knowledge_upload_bytes + 65536
        self.batch_limit = settings.knowledge_batch_upload_bytes + 65536
        self.managed_limit = 2 * 1024 * 1024

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['method'] != 'POST':
            return await self.app(scope, receive, send)
        path = scope['path']
        if path in ('/api/documents', '/api/documents/import'):
            limit = self.batch_limit if path == '/api/documents/import' else self.single_limit
        elif path.startswith('/api/managed-knowledge/'):
            limit = self.managed_limit
        else:
            return await self.app(scope, receive, send)
        for header_name, header_value in scope.get('headers') or ():
            if header_name == b'content-length':
                try:
                    declared_size = int(header_value)
                except ValueError:
                    break
                if declared_size > limit:
                    return await self._reject(scope, receive, send)
                break
        chunks, size = [], 0
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            body = message.get('body', b'')
            size += len(body)
            if size > limit:
                return await self._reject(scope, receive, send)
            chunks.append(body)
            if not message.get('more_body', False):
                break
        payload = b''.join(chunks)
        delivered = False
        async def bounded_receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {'type':'http.request', 'body':payload, 'more_body':False}
            return await receive()
        await self.app(scope, bounded_receive, send)

    @staticmethod
    async def _reject(scope, receive, send):
        state = scope.setdefault('state', {})
        request_id = state.get('request_id') or str(uuid4())
        state['request_id'] = request_id
        response = JSONResponse(
            {'code': 'request_error', 'detail': '上传请求超过大小上限', 'request_id': request_id},
            status_code=413,
            headers={'X-Request-ID': request_id},
        )
        return await response(scope, receive, send)
