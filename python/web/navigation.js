'use strict';
(() => {
  const discover=document.getElementById('proactive-board'),chat=document.getElementById('chat-panel');
  const tabs={discover:document.getElementById('nav-discover'),chat:document.getElementById('nav-chat')};
  const heading=document.querySelector('.topbar-title h1'),description=document.querySelector('.topbar-title>p');
  function show(view,{updateHash=true}={}){
    view=view==='chat'?'chat':'discover';
    discover.hidden=view!=='discover';chat.hidden=view!=='chat';
    document.querySelector('.experience-grid').dataset.view=view;
    for(const [key,tab] of Object.entries(tabs)){
      const selected=key===view;tab.classList.toggle('nav-active',selected);
      tab.setAttribute('aria-selected',String(selected));tab.tabIndex=selected?0:-1;
    }
    heading.textContent=view==='chat'?'这一餐，一起聊聊':'此刻，有什么好吃的？';
    description.textContent=view==='chat'?'说说你的想法，推荐、口味与计划都可以聊。':'根据当前位置、时间、天气与偏好，为你发现合适的选择。';
    if(updateHash&&location.hash!=='#'+view)history.replaceState(null,'','#'+view);
  }
  for(const [view,tab] of Object.entries(tabs)){
    tab.onclick=()=>show(view);
    tab.onkeydown=event=>{
      if(!['ArrowUp','ArrowDown','ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;
      event.preventDefault();const next=event.key==='Home'?'discover':event.key==='End'?'chat':view==='chat'?'discover':'chat';
      show(next);tabs[next].focus();
    };
  }
  window.AppNavigation={show};
  addEventListener('hashchange',()=>show(location.hash.slice(1),{updateHash:false}));
  show(location.hash.slice(1),{updateHash:false});
})();
