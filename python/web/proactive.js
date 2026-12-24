'use strict';
(() => {
  const $=id=>document.getElementById(id),el=(tag,text,cls)=>{const item=document.createElement(tag);if(text!==undefined)item.textContent=text;if(cls)item.className=cls;return item;};
  let generation=0,controller=null,source='demo',lastState=null,observers=[];
  const owner=()=>$('user').value;
  function restoreWeather(){try{$('weather-enabled').checked=localStorage.getItem('zhiwei:weather:'+owner())!=='off';}catch{}}
  function focusChat(){window.AppNavigation.show('chat');$('message').focus();}
  function draft(text,taskId){window.ChatUI?.draft(text,taskId);}
  function button(text,fn,cls){const b=el('button',text,cls);b.type='button';b.onclick=fn;return b;}
  function contextTile(icon,title,value,detail){const tile=el('div',undefined,'context-tile'),copy=el('div');tile.append(el('span',icon,'context-icon'));copy.append(el('span',title,'context-caption'),el('strong',value),el('small',detail));tile.append(copy);return tile;}
  function render(data,user){
    observers.forEach(observer=>observer.disconnect());observers=[];lastState=data;
    const root=$('proactive-content');root.replaceChildren();
    const weather=data.weather,clock=data.local_time.slice(11,16),isNight=data.meal_period==='night';
    $('scene-clock').textContent=clock+' · '+data.meal_label;
    $('scene-weather').textContent=weather.available?weather.label+' '+weather.temperature_c+'°C':weather.label;
    $('scene-location-label').textContent=({demo:'上海 · 演示位置',device:'浏览器定位',manual:'自定义位置'})[data.location.source];
    const hero=el('article',undefined,'scene-hero'+(isNight?' scene-night':''));
    const heroCopy=el('div',undefined,'scene-hero-copy'),tag=el('span',isNight?'NIGHT · 夜间陪伴':data.meal_label+' · 此刻为你','hero-overline');
    heroCopy.append(tag,el('h3',data.title),el('p',data.state==='ready'?data.message:data.message,'hero-description'));
    const symbol=el('div',undefined,'scene-orbit');symbol.setAttribute('aria-hidden','true');symbol.append(el('span',isNight?'☾':(weather.available&&weather.precipitation_mm>0?'☂':'✳'),'scene-symbol'),el('i','','orbit-dot'),el('i','','orbit-small'));
    hero.append(heroCopy,symbol);root.append(hero);
    const contexts=el('div',undefined,'context-grid');
    const zone='UTC'+(data.utc_offset_minutes>=0?'+':'−')+String(Math.floor(Math.abs(data.utc_offset_minutes)/60)).padStart(2,'0')+':'+String(Math.abs(data.utc_offset_minutes)%60).padStart(2,'0');
    contexts.append(contextTile('◷','时间',clock+' · '+data.meal_label,zone),contextTile('⌖','位置',data.location.source==='demo'?'上海 · 演示':data.location.source==='device'?'浏览器定位':'自定义位置','附近 '+(data.location.radius_m/1000)+' km'),
      contextTile(weather.available?'◌':'—','天气',weather.available?weather.temperature_c+'°C · '+weather.label:weather.label,weather.available?(weather.source==='Open-Meteo'?'Open-Meteo · '+weather.observed_at.slice(11,16)+' UTC':'验收模拟数据'):'不使用天气推断'),
      contextTile('♡','偏好',data.preferences.length?data.preferences.join(' / '):'暂无明确口味',data.constraints.budget_max!=null?'预算 ≤ ¥'+data.constraints.budget_max:'有忌口优先遵守'));
    root.append(contexts);
    if(weather.available){const attribution=el('p',undefined,'weather-attribution');if(weather.source==='Open-Meteo'){const a=el('a','Open-Meteo');a.href='https://open-meteo.com/';a.target='_blank';a.rel='noopener noreferrer';attribution.append('天气模型数据 · ',a,weather.cached?' · 缓存':'');}else{attribution.textContent='天气为隔离验收模拟数据';}root.append(attribution);}
    const heading=el('div',undefined,'picks-heading');heading.append(el('h3',data.cards.length?'为你挑选':'推荐状态'),el('span',data.cards.length?(data.reused?'沿用本时段推荐':'场景匹配 · '+data.cards.length+' 个选择'):'遵守你的推荐设置'));root.append(heading);
    if(!data.cards.length){
      const empty=el('div',undefined,'proactive-empty');empty.dataset.reason=data.reason_code;
      empty.append(el('span',data.state==='loading'?'◷':'☾','empty-symbol'),el('h4',data.state==='loading'?'正在准备推荐':data.reason_code==='dnd_window'||data.reason_code==='personal_quiet_hours'?'安静，也是一种懂你':'此刻先不打扰'),el('p',data.message),button('我有想法，去聊聊 ↗',focusChat, 'quiet-chat-link'));root.append(empty);
    }else{
      const list=el('div',undefined,'proactive-cards');
      data.cards.forEach((merchant,index)=>{
        const card=el('article',undefined,'proactive-card');card.dataset.merchant=merchant.merchant_id;
        const top=el('div',undefined,'proactive-card-top'),icon=el('span',({'面食':'面','轻食':'蔬','咖啡':'咖','汉堡':'堡','香锅':'锅'})[merchant.category]||'食','food-icon');
        icon.dataset.category=merchant.category;const name=el('div',undefined,'proactive-merchant');name.append(el('span',merchant.category+' · '+merchant.distance_m+' m','merchant-meta'),el('h4',merchant.name));
        const price=el('div',undefined,'pick-price');price.append(el('strong','¥'+merchant.avg_price),el('span','参考人均'));top.append(icon,name,price);card.append(top);
        const signals=el('div',undefined,'pick-signals');merchant.signals.slice(0,2).forEach(signal=>signals.append(el('span',signal)));card.append(signals);
        const products=el('div',undefined,'pick-product');merchant.products.forEach(product=>products.append(el('span',product.name+(product.price!=null?' · ¥'+product.price:''))));card.append(products);
        const actions=el('div',undefined,'pick-actions'),note=el('span','','pick-feedback');note.setAttribute('role','status');
        actions.append(button('聊聊这家 ↗',()=>draft('为什么推荐'+merchant.name+'？',data.recommendation.task_id),'pick-chat'));
        const save=button('♡ 收藏',async()=>{if(user!==owner())return;save.disabled=true;try{const response=await fetch('/v1/recommendations/'+data.recommendation.task_id+'/feedback',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:user,tenant_id:'t_demo',merchant_id:merchant.merchant_id,event_type:'favorite',idempotency_key:'page-favorite:'+data.recommendation.task_id+':'+merchant.merchant_id})});if(!response.ok)throw new Error();save.textContent='♥ 已收藏';}catch{note.textContent='收藏未完成，请重试';save.disabled=false;}},'pick-save');
        actions.append(save);card.append(actions,note);list.append(card);
        const observer=new IntersectionObserver(entries=>{if(!entries.some(entry=>entry.isIntersecting)||user!==owner())return;observer.disconnect();fetch('/v1/recommendations/'+data.recommendation.task_id+'/feedback',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:user,tenant_id:'t_demo',merchant_id:merchant.merchant_id,event_type:'impression',idempotency_key:'visible:'+data.recommendation.task_id+':'+merchant.merchant_id})}).catch(()=>{});});observer.observe(card);observers.push(observer);
      });root.append(list);
    }
    const status=el('div',undefined,'recommendation-status');status.append(el('span','','live-dot'),el('span',data.state==='ready'?'已结合当前位置、时段和有效偏好':'场景已更新 · 暂无新推荐'),el('time',clock));root.append(status);
  }
  async function refresh(){
    const user=owner();if(!user)return;const ticket=++generation;controller?.abort();controller=new AbortController();$('refresh-proactive').disabled=true;
    const lng=Number($('lng').value),lat=Number($('lat').value);
    if($('lng').value===''||$('lat').value===''||!Number.isFinite(lng)||!Number.isFinite(lat)||Math.abs(lng)>180||Math.abs(lat)>90){$('location-status').textContent='请填写有效的经纬度。';$('refresh-proactive').disabled=false;return;}
    try{
      const response=await fetch('/v1/proactive/visit',{method:'POST',headers:{'Content-Type':'application/json'},signal:controller.signal,body:JSON.stringify({user_id:user,tenant_id:'t_demo',location:{lng,lat},location_source:source,utc_offset_minutes:-new Date().getTimezoneOffset(),weather_enabled:$('weather-enabled').checked})});
      if(!response.ok)throw new Error();const data=await response.json();if(ticket!==generation||user!==owner())return;render(data,user);
    }catch(error){if(error.name==='AbortError'||ticket!==generation)return;$('proactive-content').replaceChildren(el('div','场景推荐暂时不可用。你可以继续使用对话助手，或稍后点击更新场景。','proactive-error'));}
    finally{if(ticket===generation)$('refresh-proactive').disabled=false;}
  }
  $('refresh-proactive').onclick=refresh;
  $('apply-scene').onclick=()=>{if(!$('lng').reportValidity()||!$('lat').reportValidity())return;source='manual';$('scene-controls').open=false;$('location-status').textContent='';refresh();};
  $('use-location').onclick=()=>{
    if(!navigator.geolocation){$('location-status').textContent='浏览器不支持定位，请手动填写。';return;}
    $('location-status').textContent='等待浏览器定位授权…';
    navigator.geolocation.getCurrentPosition(position=>{source='device';$('lng').value=position.coords.longitude.toFixed(4);$('lat').value=position.coords.latitude.toFixed(4);$('location-status').textContent='定位已更新。';$('scene-controls').open=false;refresh();},()=>{$('location-status').textContent='未取得定位，继续保留原位置。';},{enableHighAccuracy:false,timeout:8000,maximumAge:300000});
  };
  $('weather-enabled').onchange=()=>{try{localStorage.setItem('zhiwei:weather:'+owner(),$('weather-enabled').checked?'on':'off');}catch{}refresh();};
  const identity=document.querySelector('.identity-switch'),identityHome=identity.parentElement;
  $('open-preferences').onclick=()=>{$('preferences-dialog').insertBefore(identity,document.querySelector('#preferences-dialog .inspector'));$('preferences-dialog').showModal();};
  $('close-preferences').onclick=()=>$('preferences-dialog').close();
  $('preferences-dialog').addEventListener('close',()=>{identityHome.insertBefore(identity,document.querySelector('.sidebar-footer'));refresh();});
  $('user').addEventListener('change',()=>{lastState=null;observers.forEach(observer=>observer.disconnect());$('proactive-content').replaceChildren(el('p','正在切换用户并读取场景…','profile-note'));restoreWeather();refresh();});
  document.addEventListener('app-ready',()=>{restoreWeather();refresh();});
  document.addEventListener('app-failed',()=>{$('proactive-content').replaceChildren(el('p','服务未连接，请检查服务后刷新。','proactive-error'));});
  document.addEventListener('preferences-updated',refresh);
  // Quietly re-evaluate when returning after a time-slot boundary, never spam on focus.
  document.addEventListener('visibilitychange',()=>{if(!document.hidden&&lastState&&Date.now()-new Date(lastState.generated_at).getTime()>30*60*1000)refresh();});
  if(window.ZhiweiState==='ready'){restoreWeather();refresh();}
  else if(window.ZhiweiState==='failed'){$('proactive-content').replaceChildren(el('p','服务未连接，请检查服务后刷新。','proactive-error'));}
})();
