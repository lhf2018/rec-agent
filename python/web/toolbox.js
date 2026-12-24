'use strict';
(() => {
  const el=(tag,text,cls)=>{const element=document.createElement(tag);if(text!==undefined)element.textContent=text;if(cls)element.className=cls;return element;};
  const dialog=el('dialog');dialog.id='meal-toolbox';
  const header=el('div',undefined,'profile-header'),close=el('button','关闭');
  close.onclick=()=>dialog.close();header.append(el('h2','Tool'),close);
  const description=el('p','四个已接入的工具。选择示例填入对话，确认后执行。','profile-intro');
  const grid=el('div',undefined,'toolbox-grid');
  const items=[
    ['01','餐费预算','calculate_meal_budget · 核算剩余餐费和每餐预算。','150元分5餐，帮我算餐费'],
    ['02','消费记录','get_recent_meals · 查询确认且未撤销的消费。','最近7天吃过什么'],
    ['03','商家检索','search_local_merchants · 按位置与硬约束筛选样例餐厅。','查附近餐厅，30元以内'],
    ['04','地图入口','get_navigation_links · 生成商家地图与步行路线链接。','清汤面馆怎么走']
  ];
  for(const [icon,title,help,example] of items){
    const card=el('article',undefined,'toolbox-card'),use=el('button','填入对话 ↗');
    use.onclick=()=>{if(document.getElementById('send').disabled)return;dialog.close();window.ChatUI?.draft(example);};
    card.append(el('span',icon,'example-icon'),el('h3',title),el('p',help),el('code',example),use);grid.append(card);
  }
  dialog.append(header,description,grid,el('p','餐厅与坐标来自演示数据，不是实时商家信息。计算、查询不会下单，也不会修改你的偏好。','profile-note'));
  document.body.append(dialog);
  const open=el('button','Tool');open.id='open-toolbox';open.onclick=()=>dialog.showModal();document.querySelector('.header-actions').append(open);
  const mcp=el('dialog');mcp.id='mcp-center';
  const mcpHeader=el('div',undefined,'profile-header'),mcpClose=el('button','关闭');mcpClose.onclick=()=>mcp.close();mcpHeader.append(el('h2','MCP'),mcpClose);
  const mcpContent=el('div');mcp.append(mcpHeader,mcpContent);document.body.append(mcp);
  const mcpOpen=el('button','MCP');mcpOpen.id='open-mcp';document.querySelector('.header-actions').append(mcpOpen);
  mcpOpen.onclick=async()=>{
    mcp.showModal();mcpContent.replaceChildren(el('p','正在检查本地 MCP 服务…','profile-intro'));
    try{
      const response=await fetch('/v1/assistant-tools');if(!response.ok)throw new Error();const data=await response.json(),info=data.mcp;
      mcpContent.replaceChildren(el('p',info.name,'mcp-service-name'),el('span','本地服务可用 · stdio · 4 tools','mcp-status'),el('p','向支持 MCP 的客户端开放相同的四个工具。每个进程固定一个用户，只读调用。','profile-intro'));
      const list=el('div',undefined,'mcp-tool-list');data.tools.forEach(tool=>list.append(el('code',tool.name)));mcpContent.append(list);
      mcpContent.append(el('h3','客户端配置'),el('p','外部客户端连接尚未验证。复制以下配置到你的 MCP 客户端后，由客户端启动本地服务。','profile-note'));
      const config={mcpServers:{'zhiwei-meal-tools':{command:info.command,args:['-m',info.module,'--user-id',document.getElementById('user').value,'--tenant-id','t_demo'],env:{PYTHONPATH:info.pythonpath}}}};
      const json=JSON.stringify(config,null,2),pre=el('pre',json,'mcp-config'),copy=el('button','复制配置');
      copy.onclick=async()=>{try{await navigator.clipboard.writeText(json);copy.textContent='已复制';}catch{copy.textContent='请选中配置手动复制';}};
      mcpContent.append(pre,copy);
    }catch{mcpContent.replaceChildren(el('p','暂时无法读取 MCP 配置，请确认服务已启动。','profile-intro'));}
  };
  window.MealTools={renderResults(container,results){
    for(const result of results){
      if(!result.ok||result.tool!=='get_navigation_links')continue;
      const links=el('div',undefined,'tool-map-links');
      for(const link of result.links||[]){
        let url;try{url=new URL(link.url);}catch{continue;}
        if(url.protocol!=='https:'||url.hostname!=='www.google.com'||!url.pathname.startsWith('/maps/'))continue;
        const a=el('a',link.label+' ↗');a.href=url.href;a.target='_blank';a.rel='noopener noreferrer';links.append(a);
      }
      container.append(links);
    }
  }};
})();
