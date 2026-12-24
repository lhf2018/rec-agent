'use strict';
(() => {
  const el = (tag, text, cls) => {const e = document.createElement(tag); if(text !== undefined)e.textContent=text; if(cls)e.className=cls; return e;};
  const dialog=el('dialog');dialog.id='plan-center';
  const header=el('div',undefined,'profile-header'),close=el('button','关闭');close.onclick=()=>dialog.close();
  header.append(el('h2','我的午餐计划'),close);
  const intro=el('p','服务运行时按时检查，结果保存在这里。遵守免打扰与频控；每个时段保留 60 分钟，过期不补发。工作日指周一至周五。','profile-note');
  const status=el('p','','profile-note');status.setAttribute('role','status');
  const content=el('div');content.id='plan-list';
  const form=el('form');form.id='plan-form';form.className='plan-form';
  const fields={};
  function field(key,title,type,value,attrs={}) {const label=el('label',title),input=el('input');input.type=type;input.value=value;input.name=key;input.required=true;for(const [k,v] of Object.entries(attrs))input.setAttribute(k,v);label.append(input);form.append(label);fields[key]=input;}
  field('days','工作日数量','number',5,{min:1,max:30});
  field('budget_max','每餐预算上限（元）','number',30,{min:0.01,max:10000,step:0.01});
  field('local_time','每天检查时间','time','11:30');
  const tzlabel=el('label','计划时区'),tz=el('select');tz.name='utc_offset_minutes';
  [[480,'UTC+08:00 · 上海'],[0,'UTC+00:00'],[540,'UTC+09:00'],[-480,'UTC−08:00 · 固定偏移']].forEach(([v,t])=>tz.append(new Option(t,v)));tzlabel.append(tz);form.append(tzlabel);fields.utc_offset_minutes=tz;
  const repeatLabel=el('label','相邻交付批次不重复品类'),repeat=el('input');repeat.type='checkbox';repeat.checked=true;repeat.name='avoid_repeat_category';repeatLabel.append(repeat);form.append(repeatLabel);
  form.append(el('p','使用页面当前经纬度。今天已过检查时间则从下一个工作日开始；无合格候选时保持为空。','profile-note'));
  const submit=el('button','创建午餐计划','primary');submit.type='submit';form.append(submit);
  const refresh=el('button','刷新计划','text-button');refresh.onclick=()=>load();
  dialog.append(header,intro,form,status,refresh,content);document.body.append(dialog);
  const open=el('button','午餐计划','profile-open');open.id='open-plans';document.querySelector('.header-actions').append(open);
  let generation=0,requestId=crypto.randomUUID(),fingerprint='',timer;
  const owner=()=>document.getElementById('user').value;
  const path=user=>'/v1/users/'+encodeURIComponent(user)+'/plans';
  const query='?tenant_id=t_demo';
  const states={active:'进行中',paused:'已暂停',cancelled:'已取消',completed:'已结束',pending:'待执行',running:'执行中',delivered:'已生成推荐',skipped:'本次未推荐',missed:'已过期',needs_review:'中断待核实'};
  const reasons={delivery_window_expired:'错过有效时段',not_authorized:'个性化未授权',personal_timing_paused:'主动推荐已暂停',personal_quiet_hours:'个人免打扰时段',outside_personal_window:'不在允许时段',dnd_window:'全局免打扰时段',freq_cap:'达到全局频次上限',personal_frequency_cap:'达到个人频次上限',cooldown:'全局冷却中',personal_cooldown:'个人冷却中',no_candidates:'没有符合约束的候选',interrupted_recommendation:'执行中断，未自动重跑',plan_paused_or_cancelled:'计划已暂停或取消',category_opt_out:'已关闭相关类别推荐'};
  async function request(url,body){const r=await fetch(url,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});const d=await r.json();if(!r.ok)throw new Error(typeof d.detail==='string'?d.detail:'请检查计划参数');return d;}
  function button(title,fn){const b=el('button',title);b.type='button';b.onclick=async()=>{b.disabled=true;try{await fn();}catch(e){status.textContent=e.message;}finally{b.disabled=false;}};return b;}
  open.onclick=()=>{dialog.showModal();load();timer=setInterval(()=>load(true),15000);};
  dialog.addEventListener('close',()=>{clearInterval(timer);generation++;});
  document.getElementById('user').addEventListener('change',()=>{dialog.close();content.replaceChildren();requestId=crypto.randomUUID();fingerprint='';});
  form.onsubmit=async e=>{e.preventDefault();const user=owner(),body={days:Number(fields.days.value),budget_max:Number(fields.budget_max.value),local_time:fields.local_time.value,utc_offset_minutes:Number(tz.value),avoid_repeat_category:repeat.checked,location:{lng:Number(document.getElementById('lng').value),lat:Number(document.getElementById('lat').value)}};
    const current=JSON.stringify(body);if(current!==fingerprint){requestId=crypto.randomUUID();fingerprint=current;}body.request_id=requestId;submit.disabled=true;
    try{await request(path(user)+query,body);requestId=crypto.randomUUID();fingerprint='';await load();status.textContent='计划已创建，可随时暂停或取消。';}catch(error){status.textContent=error.message;}finally{submit.disabled=false;}
  };
  async function load(quiet=false){const token=++generation,user=owner();if(!quiet)status.textContent='正在读取计划…';try{const data=await request(path(user)+query);if(token!==generation||user!==owner()||!dialog.open)return;
    // Preserve open result panels and focused feedback controls during polling.
    if(quiet&&content.querySelector('details[open]'))return;
    content.replaceChildren();if(!quiet)status.textContent='';
    if(!data.plans.length)content.append(el('p','还没有午餐计划。','profile-note'));
    for(const plan of data.plans){const c=el('article',undefined,'profile-card plan-card');c.dataset.plan=plan.plan_id;
      c.append(el('h3',plan.data.days+' 个工作日 · 每餐 ≤ '+plan.data.budget_max+' 元'),el('p',states[plan.status]+' · '+plan.data.local_time+' · '+offset(plan.data.utc_offset_minutes)),el('p','已处理 '+plan.progress.finished+'/'+plan.progress.total+' 次 · 已生成 '+plan.progress.delivered+' 次推荐','profile-note'));
      const actions=el('div',undefined,'profile-actions');if(['active','paused'].includes(plan.status)){
        for(const [action,title] of [[plan.status==='paused'?'resume':'pause',plan.status==='paused'?'恢复':'暂停'],['cancel','取消计划']])actions.append(button(title,async()=>{await request(path(user)+'/'+plan.plan_id+'/actions'+query,{action});await load();}));
      }c.append(actions);
      const summary=plan.summary;c.append(el('p','已确认消费 '+summary.confirmed_consumptions+' 次，共 '+summary.confirmed_amount+' 元；其中 '+summary.over_budget_count+' 次超出计划预算。','profile-note'),el('p',summary.unknown_slots+' 个推荐时段尚无消费确认。生成推荐不代表已经消费。','profile-note'));
      for(const slot of plan.occurrences){const detail=el('details',undefined,'plan-slot');detail.append(el('summary',localTime(slot.due_at,plan.data.utc_offset_minutes)+' · '+states[slot.state]));
        if(slot.reason&&slot.state!=='delivered')detail.append(el('p',reasons[slot.reason]||'本次未交付推荐，可查看执行依据了解详情。','profile-note'));
        if(slot.result?.merchants?.length){for(const m of slot.result.merchants){const card=el('article',undefined,'recommendation');card.append(el('h4',m.name),el('p',m.reason));for(const p of m.products)card.append(el('p',p.name+' · '+p.reason));detail.append(card);window.ProfileUI?.attachCard(card,m,{recommendation:slot.result,run_id:slot.result.task_id});}}
        if(slot.result)detail.append(button('查看执行依据',async()=>{const d=await request('/v1/recommendation-tasks/'+slot.result.task_id+'/trace');const pre=el('pre',JSON.stringify(d,null,2),'plan-trace');detail.append(pre);}));
        c.append(detail);
      }content.append(c);
    }
  }catch(e){if(token===generation)status.textContent=e.message;}}
  function offset(minutes){return 'UTC'+(minutes>=0?'+':'−')+String(Math.floor(Math.abs(minutes)/60)).padStart(2,'0')+':'+String(Math.abs(minutes)%60).padStart(2,'0');}
  function localTime(iso,minutes){return new Date(new Date(iso).getTime()+minutes*60000).toISOString().slice(0,16).replace('T',' ');}
})();
