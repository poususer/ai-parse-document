const Port = (() => {
  const root = find('#workspace'), popup = find('#popup'), desk = find('#desk')
  const views = {}, commands = {}, state = {admin:false, user:null, path:'', args:[], tab:'', revision:0}
  const can=role=>state.user?.roles.includes(role)
  const short=value=>esc(value?.slice(0,8)||'—')
  const line=(name,value)=>`<div class="line"><span>${esc(name)}</span><strong>${esc(value??'—')}</strong></div>`
  const value=id=>find('#'+id).value.trim()
  const requireText=id=>{
    const text=value(id)
    if(!text) {find('#'+id).focus();throw new Error('请填写必填项')}
    return text
  }
  Object.assign(icons,{
    upload:'M4 15v5h16v-5M12 16V3m-5 5 5-5 5 5',
    search:'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0m-2 5 6 6',
    office:'M3 21h18M5 21V4l11-2v19m0-13h4v13M9 7h3m-3 4h3m-3 4h3',
    folder:'M2 6a2 2 0 0 1 2-2h6l2 3h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2z',
    grid:'M3 3h7v7H3zm11 0h7v7h-7zM3 14h7v7H3zm11 0h7v7h-7z',
    chart:'M3 3v18h18M7 15l5-6 4 3 5-7',
    switch:'M3 8h17l-4-4M21 16H4l4 4',
    user:'M16 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4 21a8 7 0 0 1 16 0',
    lock:'M5 11h14v10H5zm3 0V7a4 4 0 0 1 8 0v4m-4 4v2',
    retry:'M3 11a9 9 0 1 1 2 7M3 5v6h6',
    scan:'M3 8V3h5m8 0h5v5m0 8v5h-5m-8 0H3v-5m0-4h18M8 8h8M8 16h6'
  })
  const business = [['home','任务中心'],['batches','资料批次'],['companies','公司档案'],['library','模板库'],['reviews','复核队列']]
  const admin = [['templates','模板管理'],['datasets','数据集'],['parser','解析评测'],['models','模型评测'],['release','版本切换'],['access','权限'],['logs','审计']]
  const parents = {upload:'batches',batch:'batches',document:'batches',company:'companies',job:'home',new:'home',fill:'home',mapping:'templates',dataset:'datasets',compare:'parser',report:'models'}
  const esc = text => String(text ?? '').replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]))
  const act = (key,copy,style='quiet',extra='')=>`<button type="button" class="${style}" data-act="${esc(key)}" ${extra}>${copy}</button>`
  const link = (path,copy,style='quiet')=>`<a class="${style}" href="#${esc(path)}">${copy}</a>`
  const tag = (copy,tone='blue')=>`<span class="badge ${tone}">${tone==='green'||tone==='red'||tone==='yellow'?icon(tone,14):''}${copy}</span>`
  const picture = (glyph,kind='')=>`<span class="symbol ${kind}">${icon(glyph,21)}</span>`
  const title = (label,sub,glyph='file',tone='')=>`<span class="object">${picture(glyph,tone)}<span><b>${label}</b><small>${sub}</small></span></span>`
  const input = (id,caption,placeholder='',value='',extra='')=>`<label class="entry">${caption}<input id="${id}" autocomplete="off" placeholder="${esc(placeholder)}" value="${esc(value)}" ${extra}></label>`
  const choices = (key,items,chosen)=>`<div class="selects">${items.map(([value,copy,disabled])=>act(key+':'+value,copy,'pick',`aria-pressed="${value===chosen}" ${disabled?'disabled':''}`)).join('')}</div>`
  const search = (placeholder='搜索名称或编号')=>`<label class="finder">${icon('search',17)}<input type="search" aria-label="${placeholder}" placeholder="${placeholder}"></label>`
  const tabs = items => `<div class="sections">${items.map(([value,copy],index)=>act('tab:'+value,copy,'section',`aria-pressed="${state.tab?value===state.tab:index===0}"`)).join('')}</div>`
  const bar = (left,right='')=>`<div class="bar">${left}<div class="stack">${right}</div></div>`
  const rows = (heads,columns,entries)=>`<div class="ledger" style="--cols:${columns}">
    <div class="record headings">${heads.map(head=>`<span>${head}</span>`).join('')}</div>
    ${entries.map(([path,...cells])=>{
      const content = cells.map(cell=>`<div>${cell}</div>`).join('')+(path?icon('right',16):'')
      return !path?`<div class="record">${content}</div>`:path.startsWith('!')?act(path.slice(1),content,'record'):link(path,content,'record')
    }).join('')}<div class="empty" ${entries.length?'hidden':''}>${icon('search',26)}没有符合条件的记录</div></div>`
  const heading = (copy,sub,actions='',back)=>`<div class="heading"><div>${back?link(back[0],icon('back',16)+back[1],'backlink'):''}<h1>${copy}</h1><p>${sub}</p></div><div class="stack">${actions}</div></div>`
  const panel = (name,sub,body)=>`<section class="block"><h2>${name}</h2>${sub?`<p>${sub}</p>`:''}${body}</section>`
  const note = (text,kind='')=>`<div class="advice ${kind}">${icon(kind==='red'?'red':'info',17)}<span>${text}</span></div>`
  const pop = (name,body,buttons='')=>{
    popup.innerHTML = `<div class="modalTop"><span>PORTSIDE　 /　 ${short(state.user?.user_id)}</span>${act('close',icon('close'),'tool','aria-label="关闭"')}</div><h2 id="popTitle">${name}</h2>${body}<div class="warning" role="alert"></div>${buttons?`<div class="modalActions">${buttons}</div>`:''}`
    if (!popup.open) popup.showModal()
    popup.scrollTop = 0
  }
  const close = ()=>popup.close()
  const error = text=>{
    const warning = find('#popup .warning')
    if (popup.open && warning) {warning.textContent = text;warning.scrollIntoView({block:'nearest'})}
    else toast(text)
  }
  const logo = find('#desk .brand').innerHTML
  const navigation=()=>state.admin?admin:business.filter(([key])=>key!=='reviews'||can('REVIEWER'))
  const dual=()=>can('ADMIN')&&(can('OPERATOR')||can('REVIEWER'))
  const nav = ()=>{
    const current = parents[state.path] || state.path
    return `<header>${link(state.admin?'templates':'home',logo,'brand')}<nav>${navigation().map(([key,name])=>link(key,name,current===key?'chosen':'')).join('')}</nav>
      <div class="actions">${dual()?act('switch',icon('switch',16)+(state.admin?'业务工作区':'管理控制台'),'roleSwitch'):''}${act('profile',`<span>${icon('user')}</span>${icon('down',14)}`,'profile plain','aria-label="身份与退出"')}</div></header>`
  }
  const repeat = (count,fn)=>Array.from({length:count},(_,index)=>fn(index)).join('')
  const harbor = ()=>`<svg class="horizon" viewBox="0 0 860 285" preserveAspectRatio="xMaxYMax meet" fill="none" aria-hidden="true">
    <defs>
      <pattern id="slats" width="4" height="3" patternUnits="userSpaceOnUse"><path d="M1 0v3" stroke="#184d9a" opacity=".65"/></pattern>
      <pattern id="mesh" width="5" height="5" patternUnits="userSpaceOnUse"><path d="M0 5 5 0" stroke="#93c2fa" stroke-width=".8"/></pattern>
      <g id="dock" stroke="#699ade" fill="#8fb7ef" stroke-linejoin="round">
        <path d="M635 228l17-104h6l-10 104zm61 0-24-104h-6l16 104zM540 119h185v6H540z"/>
        <path d="M541 118 660 67l66 52-65-41-80 41m72 0 7-52 10 52m-10-52V52m-8 81 32 76m-10-76-30 76m-69-85v49m5-49v49m-15 0h27" fill="none" stroke-width="1.6"/>
      </g>
    </defs>
    <circle cx="537" cy="120" r="100" fill="#fff" opacity=".63"/>
    <g stroke="#fff" opacity=".9"><path d="M111 99h118q18-12 35-6 21-25 49-7 20-1 33 13h177M20 128h148m143-80h45m28 8h91m47 17h99m65 17h147M55 157h125m98-29h70m349 23h195"/></g>
    <g fill="#91b7ec" stroke="#739fdc" opacity=".64">${repeat(70,index=>`<rect x="${80+index*12}" y="${226-index*73%36}" width="16" height="54"/>`)}</g>
    <use href="#dock" transform="translate(177 52) scale(.8)"/><use href="#dock" transform="translate(108 -31) scale(1.12)"/>
    <path d="M0 229H880v59H0z" fill="#a7cdfb"/>
    ${repeat(225,index=>`<path d="M${index*317%860} ${230+index*89%56}h${8+index*61%96}" stroke="${index%4?'#fff':'#3574cf'}" opacity=".47"/>`)}
    <g stroke="#204e99" stroke-width="1.3" stroke-linejoin="round">
      <path d="M486 202v-90h21V93h60v109Z" fill="#fafcff"/><path d="M482 112h97v12h-97zm5 21h80m-31-40V53m0 6 26 34m-56-13h58m-46-11h34m-26 21V63m12 11V49" stroke-width="2.2" fill="#e3f3ff"/>
      ${repeat(11,index=>`<rect x="${487+index*8}" y="115" width="4" height="5" fill="#13458c"/>`)}
      ${repeat(17,index=>`<rect x="${492+index%6*12}" y="${139+12*Math.floor(index/6)}" width="6" height="5" fill="#578bd3"/>`)}
      ${repeat(22,index=>{
        const left=244+index%7*51,top=183-Math.floor(index/7)*21
        if ([14,19,20,21].includes(index)) return ''
        return `<rect x="${left}" y="${top}" width="50" height="20" fill="${['#679be6','#3974d4','#e4f2ff','#ffb75a','#9bc7ff'][index*7%5]}"/><rect x="${left+2}" y="${top+2}" width="46" height="16" fill="url(#slats)"/>`
      })}
      <path d="M193 180v-43m-9 13h22m-12-9 30 45m-35-9h46l20 13h362m-419-15 37 13m343-3v-23m-2 2h31v34" fill="none"/>
      <path d="M162 181h72l25 15h371l-24 46H215q-16-39-53-61Z" fill="#164caa"/>
      <path d="M180 186h48l24 15h366l-17 32H219Z" fill="url(#mesh)"/>
      <path d="M208 232h403l-5 10H215z" fill="#123778"/><circle cx="206" cy="196" r="3" fill="#fff"/>
      <path d="M213 205h31m296 7h67" stroke="#e1f5ff" stroke-width="2"/>
    </g>
    <text x="267" y="222" fill="white" font-family="Segoe UI" font-size="12" letter-spacing="5" font-weight="600">PORTSIDE</text>
    <path d="M84 244h159l20 2h299l37-3h113m-505 8h94m123-3h121" stroke="white" stroke-width="2"/>
    <g fill="#204f99">${repeat(5,index=>`<path transform="translate(${150+index*79%163} ${30+index*41%68}) rotate(${index*11-20}) scale(${.53+index*.1})" d="M0 0q12-3 21 6 9-10 25-8-17 1-25 12Q12 1 0 0"/>`)}</g>
  </svg>`
  async function render() {
    const revision=++state.revision
    const [path,...args] = location.hash.slice(1).split('/')
    if (path !== state.path || args.join('/')!==state.args.join('/')) state.tab = ''
    state.args=args
    state.path=path||'home'
    const allowed = state.path==='job'||navigation().some(([key])=>key===(parents[state.path]||state.path))
    if (!state.user) state.path='login'
    else if (!allowed || args.some(arg=>!/^[a-zA-Z0-9_-]+$/.test(arg))) state.path=state.admin?'templates':'home'
    close()
    popup.replaceChildren()
    api.dispose?.()
    api.dispose=null
    api.mounted=null
    desk.hidden=true
    root.hidden=false
    root.innerHTML='<div class="empty">正在读取…</div>'
    try {
      const content=!state.admin&&state.user&&!can('OPERATOR')&&!can('REVIEWER')
        ? panel('账号尚未授权','请联系管理员分配工作区角色。',act('logout','退出登录','ghost'))
        : await views[state.path](...args)
      if(revision!==state.revision)return
      if(state.path==='fill'&&content===undefined)return
      root.innerHTML=state.path==='login'?content:nav()+`<div class="wrap">${content}</div>`
      document.title=`${root.querySelector('h1')?.textContent||'工作区'} · Portside`
      api.mounted?.()
    } catch(reason) {
      if(revision!==state.revision)return
      desk.hidden=true
      root.hidden=false
      root.innerHTML=nav()+`<div class="wrap">${panel('暂时无法打开此页',esc(reason.message),act('retry','重新读取','soft'))}</div>`
    }
  }
  function go(path) {
    close()
    if (location.hash==='#'+path) render()
    else location.hash=path
  }
  function route() {
    render()
    window.scrollTo(0,0)
  }
  Object.assign(commands,{
    close,
    tab:key=>{state.tab=key;render()},
    retry:render,
    switch:()=>{if(dual()){state.admin=!state.admin;go(state.admin?'templates':'home')}},
    profile:()=>pop('账号与权限',line('用户编号',state.user.user_id)+line('当前角色',state.user.roles.join(' · ')),act('logout','退出登录','ghost')),
    logout:API.logout,
    pick:(key,choice)=>{
      document.querySelectorAll(`[data-act^="pick:${key}:"]`).forEach(item=>item.setAttribute('aria-pressed',item.dataset.act===`pick:${key}:${choice}`))
    }
  })
  const picked=key=>find(`[data-act^="pick:${key}:"][aria-pressed=true]`)?.dataset.act.split(':')[2]
  views.login=()=>`<div class="welcome"><div class="seaside"><div class="brand">${logo}</div>${harbor()}</div><section><div class="eyeline">PORTSIDE　 /　 WORKSPACE</div><h1>欢迎回来</h1><p>使用内网账号登录工作区。</p><form id="signin"><label class="entry">账号<input id="subject" required autocomplete="username"></label><label class="entry">密码<input id="password" required type="password" autocomplete="current-password"></label><button class="primary wide">登录 ${icon('arrow')}</button><div class="warning" role="alert"></div></form></section></div>`
  function identify(user) {
    state.user=user
    state.admin=can('ADMIN')&&!dual()
    route()
  }
  root.addEventListener('submit',async event=>{
    event.preventDefault()
    const button=event.target.querySelector('button')
    button.disabled=true
    try {identify(await API.login(value('subject'),find('#password').value))}
    catch(reason){event.target.querySelector('.warning').textContent=reason.message;button.disabled=false}
  })
  window.addEventListener('signedout',()=>{state.user=null;state.admin=false;location.hash='login';render()})
  document.addEventListener('click',async event=>{
    const el=event.target.closest('[data-act]')
    if (!el) return
    const [key,...parts]=el.dataset.act.split(':')
    const revision=state.revision
    if(el.ariaBusy==='true')return
    el.ariaBusy='true'
    try {await commands[key](...parts)}
    catch(reason){if(state.revision===revision)error(reason.message)}
    finally {el.ariaBusy='false'}
  })
  root.addEventListener('input',event=>{
    if (!event.target.matches('.finder input')) return
    const query=event.target.value.trim().toLowerCase()
    const records=[...root.querySelectorAll('.ledger .record:not(.headings)')]
    records.forEach(item=>item.hidden=!item.textContent.toLowerCase().includes(query))
    root.querySelectorAll('.ledger .empty').forEach(item=>item.hidden=records.some(entry=>!entry.hidden))
  })
  window.addEventListener('hashchange',route)
  window.addEventListener('pageshow',event=>{if(event.persisted)location.reload()})
  const start=async()=>{try{identify(await API.restore())}catch{identify(null)}}
  const identifier=id=>{
    const text=requireText(id)
    if(!/^[a-zA-Z0-9_-]+$/.test(text))throw new Error('请检查编号格式')
    return text
  }
  const show=text=>esc(typeof text==='object'?JSON.stringify(text,null,2):text)
  const details=(caption,object)=>`<details><summary>${esc(caption)}</summary><pre>${show(object)}</pre></details>`
  const api={views,commands,state,root,popup,act,link,tag,picture,title,input,choices,search,tabs,bar,rows,heading,panel,note,pop,close,error,harbor,render,go,route,esc,start,line,short,can,value,requireText,picked,identifier,details,show}
  return api
})()
