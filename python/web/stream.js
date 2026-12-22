/* Incremental SSE decoding, independent of DOM. UTF-8 may split anywhere. */
'use strict';
globalThis.AgentStream = {
  async read(response, onEvent) {
    if (!response.ok) {
      let data; try { data = await response.json(); } catch { data = {}; }
      throw new Error(typeof data.detail === 'string' ? data.detail : '请求未被接受，请稍后重试。');
    }
    if (!response.headers.get('Content-Type')?.includes('text/event-stream') || !response.body) {
      throw new Error('服务暂不支持流式响应，请刷新页面后重试。');
    }
    const reader = response.body.getReader(), decoder = new TextDecoder();
    let buffer = '', result = null;
    async function frames() {
      buffer = buffer.replace(/\r\n/g, '\n');
      let end;
      while ((end = buffer.indexOf('\n\n')) !== -1) {
        const frame = buffer.slice(0, end); buffer = buffer.slice(end + 2);
        let event = 'message'; const data = [];
        for (const line of frame.split('\n')) {
          if (line.startsWith('event:')) event = line.slice(6).trim();
          if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''));
        }
        if (!data.length) continue; // heartbeat comments
        const parsed = JSON.parse(data.join('\n'));
        if (event === 'error') throw new Error(parsed.message || '本轮处理未完成。');
        if (event === 'result') result = parsed;
        await onEvent(event, parsed);
      }
    }
    try {
      while (true) {
        const {done, value} = await reader.read();
        buffer += done ? decoder.decode() : decoder.decode(value, {stream:true});
        await frames();
        if (result) return result;
        if (done) break;
      }
      throw new Error('连接已中断，结果尚未确认。可使用原消息编号重试。');
    } finally {
      try { await reader.cancel(); } catch { /* connection may already be closed */ }
      reader.releaseLock();
    }
  }
};
