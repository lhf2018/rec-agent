'use strict';
const $ = id => document.getElementById(id);
const labels = {u_noodle_regular:'面食老客',u_dietary:'忌口与拉黑',u_newcomer:'新朋友',u_budget:'注重预算',u_conflict:'口味探索',u_opt_out:'关闭个性化'};
const kinds = {constraint:'约束',preference:'偏好',instruction:'约定',episodic:'事件'};
const sources = {user_explicit:'你明确告诉我的',feedback:'来自你的反馈',system_seed:'初始资料',behavior_inferred:'行为推断'};
const keys = {dietary_forbid:'避免食用',blocked_merchants:'不再推荐的商家',preferred_tags:'偏爱口味',long_term_categories:'偏好品类',frequent_merchants:'常去商家',instruction:'个人约定',event:'交互记录',delivery_preferences:'主动推荐时机'};
let sid='', busy=false, epoch=0, editing=null, memories=[], retryPayload=null, searchTimer;
const tenant='t_demo';
function node(tag,text,cls){const el=document.createElement(tag);if(text!==undefined)el.textContent=text;if(cls)el.className=cls;return el;}
function identity(){return 'tenant_id='+tenant;}
function uid(){return $('user').value;}
async function api(path,body,method='POST'){
  const response=await fetch(path,body===undefined?{}:{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  let data;try{data=await response.json();}catch{throw new Error('服务响应异常，请稍后重试。');}
  if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'请求格式不正确，请检查输入。');
  return data;
}
function shortText(data){const s=data.short_term||{};return [s.intent,s.budget_max!=null?s.budget_max+'元以内':'',(s.temporary_forbid||[]).length?'本次不吃'+s.temporary_forbid.join('、'):''].filter(Boolean).join(' · ');}
function newSession(){epoch++;sid='web-'+crypto.randomUUID();window.chatReferenceTask=null;retryPayload=null;$('retry').hidden=true;$('messages').replaceChildren();$('short-term').textContent='';welcome();loadSessions();}
function welcome(){const block=node('div',undefined,'welcome'),art=node('div',undefined,'welcome-art');art.setAttribute('aria-hidden','true');art.append(node('span','','bowl-steam'),node('span','','bowl'));block.append(art,node('span','LET’S TALK ABOUT FOOD','welcome-eyebrow'),node('h2','这一餐，听你的'),node('p','问推荐、换口味，或者告诉我新的忌口。\n从一句话开始。'));
  const examples=node('div',undefined,'welcome-examples');
  [['今天想吃清淡的','清爽一点','从一顿轻盈的饭开始','清'],['以后别推辣的','记住我的忌口','告诉我，之后都替你留意','忌'],['工作时不要打扰','按你的节奏来','安排合适的推荐时间','时']].forEach(([text,title,help,icon])=>{const b=node('button',undefined,'example');b.setAttribute('aria-label',text);b.append(node('span',icon,'example-icon'));const copy=node('span',undefined,'example-copy');copy.append(node('strong',title),node('small',help));b.append(copy,node('span','↗','example-arrow'));b.onclick=()=>send(text);examples.append(b);});block.append(examples);$('messages').append(block);}
function addBubble(role,text,data,existingRow){$('messages').querySelector('.welcome')?.remove();const row=existingRow||node('div',undefined,'bubble-row '+role),bubble=node('div',undefined,'bubble');row.replaceChildren();if(role==='assistant')row.append(node('div','知','avatar'));bubble.append(node('div',text,'assistant-text'));row.append(bubble);if(!existingRow)$('messages').append(row);
 if(data){if(data.state==='awaiting_user')bubble.append(node('div','等待补充','waiting-note'));
   (data.recommendation?.merchants||[]).forEach((m,i)=>{const card=node('article',undefined,'recommendation'),head=node('div',undefined,'merchant-head');head.append(node('span',String(i+1).padStart(2,'0'),'merchant-number'),node('span',m.name,'merchant-name'));card.append(head,node('p',m.reason,'merchant-reason'));m.products.forEach(p=>card.append(node('span',p.name,'product')));const b=node('button','查看推荐依据 ↗');b.onclick=()=>evidence(m,data);card.append(node('br'),b);bubble.append(card);window.ProfileUI?.attachCard(card,m,data);});
   window.MealTools?.renderResults(bubble,data.tool_results||[]);
   const statusText={awaiting_user:'已暂停，等待你的回答',received:'请求已接收，正在处理中',context_ready:'正在处理',model_turn:'正在规划',tool_pending:'正在查阅资料',validating:'正在校验结果',completed:'',degraded:'本轮采用了降级处理',failed:'本轮未完成'};const note=node('div',data.recommendation?.status==='degraded'?'推荐采用了基线降级':(statusText[data.state]??data.state),'run-note'),b=node('button','查看本轮记录');b.onclick=()=>runDetails(data.run_id);note.append(b);bubble.append(note);
 }$('messages').scrollTop=$('messages').scrollHeight;return row;}
function lock(value){busy=value;$('send').disabled=value;$('user').disabled=value;$('new-session').disabled=value;document.querySelectorAll('[data-prompt],.example').forEach(b=>b.disabled=value);$('chat-status').textContent=value?'处理中…':'';}
async function send(text,oldPayload){if(busy||!text.trim())return;const token=epoch;const payload=oldPayload||{tenant_id:tenant,user_id:uid(),message:text,message_id:crypto.randomUUID(),...(window.chatReferenceTask?{task_id:window.chatReferenceTask}:{}),scene:{scene_id:crypto.randomUUID(),trigger:'refresh',occurred_at:new Date().toISOString(),location:{lng:Number($('lng').value),lat:Number($('lat').value)},radius_m:3000}};
 if(!Number.isFinite(payload.scene.location.lng)||!Number.isFinite(payload.scene.location.lat)){return;}
 if(!oldPayload)addBubble('user',text);$('message').value='';$('retry').hidden=true;lock(true);
 const pending=addBubble('assistant',''),body=pending.querySelector('.bubble'),reply=pending.querySelector('.assistant-text');
 const progress=node('div',undefined,'stream-progress');progress.setAttribute('role','status');progress.append(node('span','','stream-dot'),node('span','已收到，正在处理…','stream-label'));body.append(progress);pending.classList.add('streaming');
 let replyText='',stageCount=0;
 try{
   const response=await fetch('/v1/sessions/'+encodeURIComponent(sid)+'/messages/stream',{
     method:'POST',headers:{'Content-Type':'application/json','Accept':'text/event-stream'},body:JSON.stringify(payload)});
   const data=await AgentStream.read(response,async(event,item)=>{
     if(token!==epoch)return;
     if(event==='status'){
       stageCount++;progress.querySelector('.stream-label').textContent=item.message;
       progress.dataset.stage=item.stage;$('chat-status').textContent=item.message;
       if(item.run_id)pending.dataset.runId=item.run_id;
     }else if(event==='reply_delta'){
       replyText+=item.text;reply.textContent=replyText;progress.querySelector('.stream-label').textContent='正在回复…';
       $('messages').scrollTop=$('messages').scrollHeight;
       // Paint validated chunks as they arrive; never render model/tool drafts.
       await new Promise(resolve=>requestAnimationFrame(resolve));
     }
   });
   if(token!==epoch)return;
   pending.classList.remove('streaming');addBubble('assistant',data.reply,data,pending);pending.dataset.progressEvents=String(stageCount);
   $('short-term').textContent=shortText(data);retryPayload=null;window.chatReferenceTask=null;
   if(data.state==='received'){
     retryPayload=payload;$('retry').hidden=false;
     pending.querySelector('.bubble').append(node('div','仍在处理中，请稍后点击重试。','hint'));
   }
   await Promise.all([loadMemories(),loadSessions(),loadTiming()]);
   document.dispatchEvent(new CustomEvent('preferences-updated'));
 }catch(error){if(token===epoch){
   pending.classList.remove('streaming');progress.remove();
   if(!replyText)reply.textContent='这次未能完成：'+error.message;
   else body.append(node('p','连接中断，以上内容尚未确认完整：'+error.message,'error'));
   retryPayload=payload;$('retry').hidden=false;
 }}finally{lock(false);$('message').focus();}}
async function loadSessions(){const token=epoch;try{const data=await api('/v1/users/'+uid()+'/sessions?'+identity());if(token!==epoch)return;$('session-count').textContent=data.sessions.length;$('sessions').replaceChildren();data.sessions.forEach(s=>{const b=node('button',s.intent||('对话 '+s.session_id.slice(-6)));b.title=s.session_id;b.className=s.session_id===sid?'selected':'';b.onclick=()=>openSession(s.session_id);$('sessions').append(b);});}catch(e){$('sessions').textContent='历史暂不可用';}}
async function openSession(id){if(busy)return;window.AppNavigation.show('chat');epoch++;sid=id;const token=epoch;retryPayload=null;$('retry').hidden=true;$('short-term').textContent='';try{const data=await api('/v1/sessions/'+encodeURIComponent(sid)+'/messages?user_id='+uid()+'&'+identity());if(token!==epoch)return;$('messages').replaceChildren();data.messages.forEach((m,i)=>{if(m.role==='user')addBubble('user',m.content);else{const prev=data.messages[i-1];addBubble('assistant',m.content,prev?.response);if(prev?.response)$('short-term').textContent=shortText(prev.response);}});if(!data.messages.length)welcome();loadSessions();}catch(e){addBubble('assistant',e.message);}}
function memoryValue(m){if(m.content.key==='delivery_preferences'){try{const p=JSON.parse(m.content.value);return (p.enabled===false?'主动推荐已暂停':'主动推荐开启')+' · 最多 '+(p.max_per_day??10)+' 次 / 24小时';}catch{return '时机约定';}}return Array.isArray(m.content.value)?m.content.value.join('、'):String(m.content.value);}
async function loadMemories(){const token=epoch;try{const params=new URLSearchParams({tenant_id:tenant});if($('memory-search').value)params.set('keyword',$('memory-search').value);if($('memory-type').value)params.set('memory_type',$('memory-type').value);const data=await api('/v1/users/'+uid()+'/memories?'+params);if(token!==epoch)return;memories=data.memories;$('memory-count').textContent=memories.length;$('memories').replaceChildren();if(!memories.length)$('memories').append(node('div','暂无匹配记忆','empty'));
 memories.forEach(m=>{const card=node('article',undefined,'memory'),head=node('div',undefined,'memory-title');head.append(node('span',keys[m.content.key]||'个人记忆'),node('span',kinds[m.memory_type]||m.memory_type,'memory-kind'));card.append(head,node('div',memoryValue(m),'memory-value'),node('div',m.expires_at?'有效至 '+new Date(m.expires_at).toLocaleString():'长期有效','memory-expiry'));const actions=node('div',undefined,'memory-actions'),edit=node('button','修改'),del=node('button','删除','danger');edit.onclick=()=>{if(m.content.key==='delivery_preferences'){tab('timing');return;}editing=m;$('edit-value').value=Array.isArray(m.content.value)?m.content.value.join('，'):m.content.value;$('edit-expiry').value=m.expires_at?localDate(m.expires_at):'';$('edit-error').textContent='';$('memory-dialog').showModal();};del.onclick=async()=>{if(del.dataset.confirm!=='yes'){del.textContent='确认删除';del.dataset.confirm='yes';return;}del.disabled=true;try{await api('/v1/users/'+uid()+'/memories/'+m.memory_id+'?'+identity(),{},'DELETE');await Promise.all([loadMemories(),loadTiming()]);}catch(e){del.disabled=false;del.textContent=e.message;}};const source=node('button','查看来源');source.onclick=()=>{const c=$('evidence-content');c.replaceChildren(node('p','来源：'+(sources[m.source]||m.source)),node('p','记录时间：'+new Date(m.created_at).toLocaleString()),node('code','记忆 ID：'+m.memory_id,'evidence-id'),node('code','关联依据：'+(m.evidence_ref||'未关联'),'evidence-id'));$('evidence-dialog').showModal();};actions.append(edit,del,source);card.append(actions);$('memories').append(card);});
 }catch(e){$('memories').replaceChildren(node('p','记忆读取失败：'+e.message,'error'));}}
function localDate(iso){const d=new Date(iso);return new Date(d-d.getTimezoneOffset()*60000).toISOString().slice(0,16);}
function tab(name){$('memory-panel').hidden=name!=='memory';$('timing-panel').hidden=name!=='timing';$('tab-memory').setAttribute('aria-selected',String(name==='memory'));$('tab-timing').setAttribute('aria-selected',String(name==='timing'));}
async function loadTiming(){const token=epoch;try{const data=await api('/v1/users/'+uid()+'/delivery-preferences?'+identity());if(token!==epoch)return;const p=data.preferences;$('timing-enabled').checked=p.enabled;$('timing-offset').value=p.utc_offset_minutes;$('timing-cap').value=p.max_per_day;$('timing-cooldown').value=p.cooldown_minutes;[['preferred',p.preferred_hours],['quiet',p.quiet_hours]].forEach(([prefix,windows])=>{$(prefix+'-start').value=windows[0]?.[0]??'';$(prefix+'-end').value=windows[0]?.[1]??'';});$('timing-status').textContent=data.personalization_enabled?'全局频次上限为 '+data.global_cap+' 次 / 24小时。':'当前用户关闭个性化；保存时机不会重新开启主动推送。';}catch(e){$('timing-status').textContent=e.message;}}
async function evidence(m,data){const c=$('evidence-content');c.replaceChildren(node('h3',m.name),node('p',m.reason));(m.evidence_ids||[]).forEach(id=>c.append(node('code','商家证据 · '+id,'evidence-id')));(m.memory_ids||[]).forEach(id=>{const known=memories.find(x=>x.memory_id===id);c.append(node('p',known?'使用记忆：'+memoryValue(known):'历史记忆 · '+id));});m.products.forEach(p=>c.append(node('p',p.name+'：'+p.reason)));c.append(node('p','推荐任务：'+data.recommendation.task_id,'hint'));$('evidence-dialog').showModal();}
async function runDetails(id){try{const data=await api('/v1/runs/'+id+'?user_id='+uid()+'&'+identity());const c=$('evidence-content');c.replaceChildren(node('p','运行状态：'+data.run.state));data.events.filter(e=>['state_transition','memory_proposal','conversation_loop','degradation'].includes(e.kind)).forEach(e=>{if(e.kind==='state_transition')c.append(node('p',e.previous+' → '+e.next+' · '+e.reason));else if(e.kind==='memory_proposal')c.append(node('p','记忆提议：'+(e.result.ok?'已接受':'已拒绝')+' · '+e.result.reason));else if(e.kind==='degradation')c.append(node('p','降级：'+e.reason));});const detail=node('details'),summary=node('summary','展开完整记录');detail.append(summary,node('pre',JSON.stringify(data,null,2)));c.append(detail);$('evidence-dialog').showModal();}catch(e){addBubble('assistant','记录读取失败：'+e.message);}}
$('composer').onsubmit=e=>{e.preventDefault();send($('message').value);};$('message').onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();send($('message').value);}};
$('retry').onclick=()=>retryPayload&&send(retryPayload.message,retryPayload);$('new-session').onclick=()=>{newSession();window.AppNavigation.show('chat');$('message').focus();};
$('user').onchange=()=>{newSession();loadMemories();loadTiming();};document.querySelectorAll('[data-prompt]').forEach(b=>b.onclick=()=>send(b.dataset.prompt));
$('tab-memory').onclick=()=>tab('memory');$('tab-timing').onclick=()=>tab('timing');$('refresh-memories').onclick=loadMemories;$('memory-type').onchange=loadMemories;$('memory-search').oninput=()=>{clearTimeout(searchTimer);searchTimer=setTimeout(loadMemories,250);};
$('cancel-edit').onclick=()=>$('memory-dialog').close();$('close-evidence').onclick=()=>$('evidence-dialog').close();
$('edit-form').onsubmit=async e=>{e.preventDefault();const content={...editing.content,value:Array.isArray(editing.content.value)?$('edit-value').value.split(/[,，、\n]+/).map(x=>x.trim()).filter(Boolean):$('edit-value').value.trim()};try{await api('/v1/users/'+uid()+'/memories/'+editing.memory_id+'?'+identity(),{content,expires_at:$('edit-expiry').value?new Date($('edit-expiry').value).toISOString():null},'PATCH');$('memory-dialog').close();await loadMemories();}catch(error){$('edit-error').textContent=error.message;}};
$('timing-form').onsubmit=async e=>{e.preventDefault();const windows=prefix=>{const start=$(prefix+'-start').value,end=$(prefix+'-end').value;if(start===''&&end==='')return [];if(start===''||end==='')throw new Error('请完整填写时段的起止小时。');return [[Number(start),Number(end)]];};$('save-timing').disabled=true;try{const body={enabled:$('timing-enabled').checked,utc_offset_minutes:Number($('timing-offset').value),max_per_day:Number($('timing-cap').value),cooldown_minutes:Number($('timing-cooldown').value),quiet_hours:windows('quiet'),preferred_hours:windows('preferred')};await api('/v1/users/'+uid()+'/delivery-preferences?'+identity(),body,'PUT');await loadMemories();$('timing-status').textContent='已保存，将在后续主动推荐触发时执行。';}catch(error){$('timing-status').textContent=error.message;}finally{$('save-timing').disabled=false;}};
window.ChatUI={draft(text,taskId){if(busy)return false;if(taskId){newSession();window.chatReferenceTask=taskId;}else{window.chatReferenceTask=null;}window.AppNavigation.show('chat');$('message').value=text;$('message').focus();return true;}};
(async()=>{try{const cfg=await api('/v1/client-config');cfg.users.forEach(u=>$('user').append(new Option(labels[u.user_id]||u.user_id,u.user_id)));$('mode').textContent=cfg.mode==='live'?'已连接':'演示模式';newSession();await Promise.all([loadMemories(),loadTiming()]);window.ZhiweiState='ready';document.dispatchEvent(new CustomEvent('app-ready'));}catch(e){$('mode').textContent='服务未连接';$('messages').append(node('p',e.message,'error'));window.ZhiweiState='failed';document.dispatchEvent(new CustomEvent('app-failed'));}})();
