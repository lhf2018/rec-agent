/* Run: node tests/stream_client_check.cjs (stdlib only; no package install). */
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
vm.runInThisContext(fs.readFileSync(path.join(__dirname,'../web/stream.js'),'utf8'));
function response(raw,size=1){
 const bytes=new TextEncoder().encode(raw);let pos=0;
 return new Response(new ReadableStream({pull(controller){
  if(pos>=bytes.length){controller.close();return;}
  controller.enqueue(bytes.slice(pos,pos+size));pos+=size;
 }}),{headers:{'Content-Type':'text/event-stream; charset=utf-8'}});
}
(async()=>{
 for(const newline of ['\n','\r\n']){
  const raw=[': heartbeat','','event: status','data: {"message":"正在筛选…"}','','event: reply_delta','data: {"text":"清淡🥗\\n面食"}','','event: result','data: {"reply":"清淡🥗\\n面食","state":"completed"}','',''].join(newline);
  const events=[];const result=await AgentStream.read(response(raw),async(name,data)=>events.push([name,data]));
  assert.equal(result.state,'completed');assert.equal(events.length,3);
  assert.equal(events[1][1].text,'清淡🥗\n面食');
 }
 await assert.rejects(()=>AgentStream.read(response('event: reply_delta\ndata: {"text":"partial"}\n\n'),()=>{}),/连接已中断/);
 await assert.rejects(()=>AgentStream.read(response('event: error\ndata: {"message":"处理失败"}\n\n'),()=>{}),/处理失败/);
 await assert.rejects(()=>AgentStream.read(new Response('{"detail":"conflict"}',{status:409}),()=>{}),/conflict/);
 await assert.rejects(()=>AgentStream.read(new Response('{}'),()=>{}),/不支持流式/);
 assert.equal((await AgentStream.read(response('event: result\ndata: {"reply":""}\n\n',999),()=>{})).reply,'');
 console.log('SSE_CLIENT_CHECK_PASS: split UTF-8, emoji, CRLF, heartbeat, terminal result, incomplete/error and HTTP errors');
})().catch(error=>{console.error(error);process.exitCode=1;});
