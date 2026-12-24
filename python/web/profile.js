'use strict';
(() => {
  const el=(tag,text,cls)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e;};
  const dims={category:'喜欢的品类',taste:'口味偏好',merchant:'常选商家',price_range:'消费金额区间',meal_time:'用餐时间',novelty:'新鲜感倾向'};
  const events={impression:'看到推荐',click:'查看详情',select:'明确选择',favorite:'收藏',unfavorite:'取消收藏',dislike:'不喜欢',not_interested:'不感兴趣',dismiss:'关闭',order:'手动确认下单',consume:'已确认消费',rating:'评价',correction:'纠正',repeat_purchase:'重复购买标记',undo:'撤销'};
  const source={explicit:'我明确告诉你的',inferred:'根据行为推测',seeded:'初始资料',confirmed:'我已经确认'};
  const dialog=el('dialog');dialog.id='profile-center';
  const header=el('div',undefined,'profile-header'),close=el('button','关闭');close.onclick=()=>dialog.close();header.append(el('h2','口味、记录与学习设置'),close);
  const nav=el('nav',undefined,'profile-nav'),content=el('div'),status=el('p','','profile-note');status.setAttribute('role','status');
  dialog.append(header,el('p','查看记住的口味、核对历史记录，或调整学习开关。','profile-intro'),nav,status,content);document.body.append(dialog);
  dialog.addEventListener('close',()=>document.dispatchEvent(new CustomEvent('preferences-updated')));
  const open=el('button','口味与记录','profile-open');open.id='open-profile';document.querySelector('.header-actions').append(open);
  let current='preferences',generation=0;
  const owner=()=>document.getElementById('user').value;
  const base=(user)=>'/v1/users/'+encodeURIComponent(user);
  const query='?tenant_id=t_demo';
  async function request(url,body,method='POST') {const r=await fetch(url,body===undefined?{}:{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});const data=await r.json();if(!r.ok)throw new Error(typeof data.detail==='string'?data.detail:'操作未完成，请检查输入');return data;}
  function button(text,fn){const b=el('button',text);b.onclick=async()=>{b.disabled=true;try{await fn();}catch(e){status.textContent=e.message;}finally{b.disabled=false;}};return b;}
  const tabs={preferences:'口味与忌口',history:'选择与消费记录',privacy:'学习设置'};
  const descriptions={preferences:'这里是推荐会参考的口味和忌口。明确告诉我的与根据行为推测的会分别标明，你可以查看依据或纠正。',history:'查看推荐浏览、选择、收藏和确认消费的记录；记录有误可以撤销。',privacy:'决定是否从新行为学习、是否使用已有偏好推荐，也可以清除学到的偏好或行为记录。'};
  for(const [key,title] of Object.entries(tabs)){const b=button(title,()=>load(key));b.dataset.tab=key;nav.append(b);}
  open.onclick=()=>{dialog.showModal();load(current);};
  document.getElementById('user').addEventListener('change',()=>{generation++;dialog.close();});
  async function load(tab=current){
    current=tab;const ticket=++generation,user=owner();status.textContent='正在读取…';content.replaceChildren();nav.querySelectorAll('button').forEach(b=>b.setAttribute('aria-selected',String(b.dataset.tab===tab)));
    try{const data=await request(base(user)+'/profile'+query);if(ticket!==generation||user!==owner())return;status.textContent='';
      content.append(el('p',descriptions[tab],'profile-description'));
      if(tab==='preferences'){
        const summary=el('article',undefined,'profile-card profile-summary');summary.append(el('h3','目前记住的口味'),el('p',data.summary));content.append(summary);
        preferences(data,user);
        const trends=el('details',undefined,'profile-changes');trends.append(el('summary','最近口味有什么变化'));content.append(trends);changes(data.changes,trends);
      }
      if(tab==='history')await history(user);
      if(tab==='privacy')privacy(data.settings,user);
    }catch(e){if(ticket===generation)status.textContent=e.message;}
  }
  function preferences(data,user){
    const grid=el('div',undefined,'profile-grid');content.append(grid);
    data.explicit_memories.forEach(m=>{const c=el('article',undefined,'profile-card');c.append(el('span','我明确告诉你的','tag'),el('h3',m.memory_type==='constraint'?'必须遵守的约束':'明确偏好'),el('p',Array.isArray(m.content.value)?m.content.value.join('、'):m.content.value),el('p','在顶部「偏好设置 → 个人记忆」中修改或删除。','profile-note'));grid.append(c);});
    const seeded=[...data.seeded.categories,...data.seeded.tastes,...data.seeded.merchants];if(seeded.length){const c=el('article',undefined,'profile-card');c.append(el('span','初始资料','tag'),el('p',seeded.join('、')));grid.append(c);}
    const global=data.preferences.filter(p=>!Object.keys(p.context_scope).length);
    const contextual=data.preferences.filter(p=>Object.keys(p.context_scope).length&&p.status!=='insufficient').sort((a,b)=>b.confidence-a.confidence).slice(0,6);
    for(const p of [...global,...contextual]){const c=el('article',undefined,'profile-card');c.dataset.preference=p.preference_id;c.dataset.scope=Object.keys(p.context_scope).length?'context':'global';c.append(el('span',source[p.source]||p.source,'tag'),el('h3',(dims[p.dimension]||p.dimension)+' · '+(p.display_value||p.value)));if(c.dataset.scope==='context')c.append(el('span',({weekday:'工作日',weekend:'周末'}[p.context_scope.day_type]||'')+' · '+({lunch:'午餐',dinner:'晚餐',other:'其他时段'}[p.context_scope.meal]||''),'tag'));
      const bar=el('progress');bar.max=1;bar.value=p.confidence;c.append(bar,el('p',p.status==='insufficient'?'证据不足，暂不影响长期排序':p.score<0?'倾向避免':'倾向喜欢'),el('p',p.evidence_count+' 条独立依据 · 可信度 '+Math.round(p.confidence*100)+'%','profile-note'));
      const actions=el('div',undefined,'profile-actions');actions.append(button('查看依据',()=>showEvidence(user,p.preference_id)));
      for(const [key,title] of [['confirm','确认'],['correct','修改'],['reject','否定'],['delete','删除']])actions.append(button(title,async()=>{
        if(key==='correct'){editPreference(user,p);return;}
        await request(base(user)+'/preferences/'+p.preference_id+query,{action:key});await load();status.textContent='已'+title+'，重建画像后也会保留你的决定。';
      }));c.append(actions);grid.append(c);
    }
    if(!grid.children.length)grid.append(el('p','暂无足够数据。可以先告诉我喜欢什么，再记录独立的选择或消费。','profile-card'));
    content.append(el('p','可信度为可解释的启发式分数，不是真实概率。临时要求只保存在当前会话。','profile-note'));
  }
  function modal(title){const d=el('dialog'),h=el('h2',title),body=el('div'),b=el('button','关闭');b.onclick=()=>d.close();d.append(h,body,b);d.addEventListener('close',()=>d.remove());document.body.append(d);d.showModal();return {d,body};}
  async function showEvidence(user,pid){const result=await request(base(user)+'/preferences/'+pid+'/evidence'+query);if(user!==owner())return;const {body}=modal('这个判断从何而来');body.append(el('p',result.explanation));const list=el('div',undefined,'profile-evidence-list');result.events.forEach(e=>list.append(el('p',new Date(e.event_time).toLocaleString()+' · '+(events[e.event_type]||e.event_type)+' · '+(e.facts.merchant_name||e.facts.category||'未命名商家'))));body.append(list,el('p',result.confidence_note,'profile-note'));}
  function editPreference(user,p){const {d,body}=modal('纠正我的判断'),form=el('form',undefined,'profile-form'),label=el('label','你确认的偏好值'),input=el('input');input.value=p.value;input.required=true;input.maxLength=100;label.append(input);const submit=el('button','保存纠正');submit.type='submit';form.append(label,el('p','这会保存为你确认的偏好，并抑制原判断。','profile-note'),submit);form.onsubmit=async e=>{e.preventDefault();submit.disabled=true;try{await request(base(user)+'/preferences/'+p.preference_id+query,{action:'correct',value:input.value});d.close();await load();}catch(err){body.append(el('p',err.message));}finally{submit.disabled=false;}};body.append(form);}
  async function history(user){const controls=el('div',undefined,'profile-controls'),start=el('input'),end=el('input');start.type=end.type='date';for(const [title,input] of [['开始日期',start],['结束日期',end]]){const l=el('label',title);l.append(input);controls.append(l);}const list=el('div',undefined,'profile-grid');let tick=0;
    async function fetchHistory(){const turn=++tick;const params=new URLSearchParams({tenant_id:'t_demo'});if(start.value)params.set('start',new Date(start.value+'T00:00:00').toISOString());if(end.value)params.set('end',new Date(end.value+'T23:59:59').toISOString());const result=await request(base(user)+'/events?'+params);if(turn!==tick||user!==owner()||current!=='history')return;list.replaceChildren();const invalid=new Set(result.events.filter(e=>['undo','correction','unfavorite'].includes(e.event_type)).map(e=>e.metadata.target_event_id));
      result.events.slice().reverse().forEach(e=>{const c=el('article',undefined,'profile-card');c.append(el('h3',events[e.event_type]||e.event_type),el('p',(e.facts.merchant_name||e.facts.category||'历史商家')),el('p',new Date(e.event_time).toLocaleString(),'profile-note'));if(e.event_type==='consume')c.append(el('p','确认金额：'+e.metadata.amount+' 元'));if(invalid.has(e.event_id))c.append(el('span','已撤销或纠正','tag'));else if(!['undo','correction','unfavorite','repeat_purchase'].includes(e.event_type))c.append(button('撤销错误记录',async()=>{await request('/v1/user-events',{user_id:user,tenant_id:'t_demo',event_type:'undo',idempotency_key:'undo:'+e.event_id,metadata:{target_event_id:e.event_id}});await fetchHistory();}));list.append(c);});if(!result.events.length)list.append(el('p','这个时间范围暂无行为记录。'));}
    controls.append(button('筛选',fetchHistory));content.append(controls,list);await fetchHistory();
  }
  function changes(data,target){target.append(el('p',data.message,'profile-note'));if(!data.sufficient)return;for(const p of data.items){const c=el('article',undefined,'profile-card'),row=el('div',undefined,'profile-trend'),bar=el('progress');bar.max=1;bar.value=p.recent_count/p.recent_total;row.append(el('strong',p.category),bar,el('span',(p.delta>=0?'↑ ':'↓ ')+Math.abs(p.delta*100).toFixed(0)+'%'));c.append(row,el('p','最近7天 '+p.recent_count+'/'+p.recent_total+' 次；此前23天 '+p.prior_count+'/'+p.prior_total+' 次'));target.append(c);}}
  function privacy(settings,user){for(const [key,title,help] of [['learning_enabled','从我的选择中学习口味','关闭后仍会保留行为记录，但不再从新行为学习；已经学到的偏好保留。'],['personalization_enabled','用已学到的口味推荐','关闭后不再根据学到的口味调整排序；明确设置的忌口和预算仍会遵守。']]){const row=el('label',undefined,'profile-setting'),text=el('div'),input=el('input');text.append(el('strong',title),el('p',help,'profile-note'));input.type='checkbox';input.checked=settings[key];input.setAttribute('aria-label',title);input.onchange=async()=>{input.disabled=true;try{settings[key]=input.checked;await request(base(user)+'/learning-settings'+query,settings,'PUT');status.textContent='已保存，下一次请求立即生效。';}catch(e){input.checked=!input.checked;settings[key]=input.checked;status.textContent=e.message;}finally{input.disabled=false;}};row.append(text,input);content.append(row);}
    content.append(el('p','学习来源：你选择、收藏、反馈及手动确认的消费。没有接入支付或订单系统，选择不代表下单。','profile-note'));
    content.append(el('h3','清除数据','profile-section-title'));
    for(const [raw,title,help] of [[false,'清除学到的偏好','保留行为记录，清除当前学到的判断；不会在下次重新计算时自动恢复。'],[true,'删除行为记录','删除浏览、选择、收藏、消费等原始行为记录及相关反馈副本。历史聊天、推荐任务与运行记录仍保留。']]){const row=el('div',undefined,'profile-card');let confirmed=false;const b=button(title,async()=>{if(!confirmed){confirmed=true;b.textContent='确认'+title;return;}await request(base(user)+'/learning-data'+query+'&confirm=true&raw_events='+raw,{},'DELETE');await load();status.textContent='已清除。明确记忆和硬约束仍可在个人记忆中管理。';});row.append(b,el('p',help,'profile-note'));content.append(row);}
  }
  function attachCard(card,m,data){const user=owner(),task=data.recommendation.task_id,actions=el('div',undefined,'feedback-actions'),note=el('span','','feedback-status');note.setAttribute('role','status');let last=null;
    async function submit(type,extra={},key){const result=await request('/v1/recommendations/'+task+'/feedback',{user_id:user,tenant_id:'t_demo',merchant_id:m.merchant_id,event_type:type,idempotency_key:key||crypto.randomUUID(),...extra});last=result.event;note.textContent=({select:'已选择，这不代表真实下单',favorite:'已收藏',not_interested:'已记录不感兴趣',consume:'已记录你确认的真实消费',undo:'已撤销反馈'})[type]||'已记录';return result;}
    for(const [type,title] of [['select','就选这家'],['favorite','收藏'],['not_interested','不感兴趣']]){let key='card:'+task+':'+m.merchant_id+':'+type;actions.append(button(title,async()=>{if(user!==owner())return;await submit(type,{},key);}));}
    actions.append(button('吃过了',async()=>{const {d,body}=modal('确认真实消费'),form=el('form',undefined,'profile-form'),products=el('select'),amount=el('input'),learn=el('input');m.products.forEach(p=>products.append(new Option(p.name,p.product_id)));amount.type='number';amount.min='0';amount.max='100000';amount.step='.01';amount.required=true;amount.setAttribute('aria-label','真实消费金额');learn.type='checkbox';learn.checked=true;for(const [name,input] of [['实际吃了什么',products],['真实消费金额（元）',amount],['允许从这次消费学习',learn]]){const l=el('label',name);l.append(input);form.append(l);}const save=el('button','确认吃过并记录');save.type='submit';form.append(save);let key=crypto.randomUUID();form.onsubmit=async e=>{e.preventDefault();save.disabled=true;try{if(user!==owner())return;await submit('consume',{product_id:products.value,metadata:{confirmed:true,amount:Number(amount.value)},learn:learn.checked},key);d.close();}catch(error){body.append(el('p',error.message));}finally{save.disabled=false;}};body.append(form);}));
    actions.append(button('为什么推荐',async()=>{const {body}=modal('个性化推荐解释'),s=m.score_details;if(!s||!Object.keys(s).length){body.append(el('p','本次使用原有基础推荐，没有应用行为画像加分。'),el('p',m.reason));return;}for(const [k,title] of Object.entries({base_score:'原始得分',preference_score:'偏好得分',context_score:'场景得分',novelty_score:'新鲜感',repetition_penalty:'重复惩罚',diversity_penalty:'批内多样性惩罚',final_score:'最终得分'}))body.append(el('p',title+'：'+Number(s[k]||0).toFixed(3)));body.append(el('p','实际引用 '+s.explanation_evidence_refs.length+' 条行为证据，'+s.ranking_preference_ids.length+' 条排序偏好。','profile-note'));for(const pid of s.ranking_preference_ids)body.append(button('查看这条偏好依据',()=>showEvidence(user,pid)));}));
    actions.append(button('撤销反馈',async()=>{if(!last||last.event_type==='undo'){note.textContent='本卡片暂无可撤销的新反馈；较早记录请到「口味与记录 → 选择与消费记录」中管理。';return;}await submit('undo',{metadata:{target_event_id:last.event_id}},'undo:'+last.event_id);}));
    card.append(actions,note);
    // Record exposure only when the card actually enters the viewport.
    const observer=new IntersectionObserver(entries=>{if(entries.some(e=>e.isIntersecting)){observer.disconnect();request('/v1/recommendations/'+task+'/feedback',{user_id:user,tenant_id:'t_demo',merchant_id:m.merchant_id,event_type:'impression',idempotency_key:'visible:'+task+':'+m.merchant_id}).catch(()=>{});}});observer.observe(card);
  }
  window.ProfileUI={attachCard,load};
})();
