(() => {
  const {views,commands,root,popup,state,act,link,esc,short,line,note,pop,go,details,choices,picked,can}=Port
  const desk=find('#desk'),viewer=find('#viewer'),viewport=find('#viewport'),review=find('#review')
  const image=find('#raster'),sheet=find('#sheets'),wire=find('#link')
  const tiers={DOCUMENT_EXTRACTED:'文档提取',RULE_DERIVED:'规则推导',TEMPLATE_DEFAULT:'模板默认',ABSTAIN_NULL:'留空'}
  const levels={red:'红警',yellow:'提醒',green:'通过'}
  const status=tone=>`<span class="status ${tone}">${icon(tone,22)}</span>`
  const evidence=items=>items.map(item=>`<div class="quote">${icon('file',17)}
    ${link(`document/${item.doc_id}/${item.page}`,`文档 ${short(item.doc_id)} · 第 ${item.page} 页 ${icon('open',14)}`)}
    <p>${esc(item.evidence_snippet||JSON.stringify(item.bbox))}</p></div>`).join('')
  const conflicts=items=>items.map(item=>`<h3>异文裁决 · ${esc(item.decision)}</h3>
    <p class="hint">${esc(item.field_path)}　${esc(item.reason)}</p>${line('采用值',item.selected_value)}
    ${item.candidates.map(source=>`<div class="source"><b>${esc(source.authority_level||'—')}</b><div>
    ${esc(source.normalized_value??source.raw_value)}<small>${esc(source.evidence_snippet)}</small></div>
    ${link(`document/${source.doc_id}/${source.page}`,`第 ${source.page} 页`)}</div>`).join('')}`).join('')
  Object.assign(Port,{tiers,evidence,conflicts})
  views.fill=async id=>{
    const revision=state.revision,base='/fill-tasks/'+id
    const task=await API.get(base)
    const [report,template,fields,meta,companies]=await Promise.all([
      API.collect(base+'/report'),API.get('/templates/'+task.template_id),API.list(`/templates/${task.template_id}/fields`),
      task.pdf_available?API.get(base+'/preview'):null,API.list('/companies')
    ])
    if(revision!==state.revision)return
    const company=companies.find(item=>item.company_id===task.company_id)
    const mapping=new Map(fields.map(field=>[field.template_field_id,field]))
    const items=report.items.map((item,index)=>{
      const field=mapping.get(item.template_field_id)
      const name=field?.tu?.match(/[\u3400-\u9fff][^（(]*/)?.[0].trim()||field?.tu||item.field_id
      return {...item,index,tone:item.alert_level.toLowerCase(),field,name}
    })
    const reds=items.filter(item=>item.tone==='red')
    const defaults=items.filter(item=>item.output_value===null&&item.field?.default_rule?.enabled)
    const ordered=[...items].sort((first,second)=>Object.keys(levels).indexOf(first.tone)-Object.keys(levels).indexOf(second.tone))
    const counts=report.summary.alert_counts||{}
    const score=report.task_trust_score
    const profile=task.company_id&&task.base_profile_version_id?`company/${task.company_id}/${task.base_profile_version_id}`:''
    const templateName=fields.length===166&&fields.some(field=>field.field_id==='b001')?'海关保证金申请表':esc(template.template_key)
    let page=0,zoom=100,filter=reds.length||counts.YELLOW?'all':'green',selected,active,sequence=0,objectUrl,clock
    const off=new AbortController()
    const listen=(node,event,fn)=>node.addEventListener(event,fn,{signal:off.signal})
    const controls=()=>{
      const tool=(key,glyph,label,disabled=false)=>act(key,icon(glyph),'tool',`data-do="${key}" aria-label="${label}" title="${label}" ${disabled?'disabled':''}`)
      find('#controls').innerHTML=tool('prev','left','上一页',page<=1)+`<span class="pages">${page} <em>/</em> <small>${meta.page_count}</small></span>`+
        tool('next','right','下一页',page>=meta.page_count)+'<i></i>'+tool('minus','minus','缩小',zoom<=75)+
        act('fit',zoom+'%','plain scale',`aria-label="${zoom===100?'适合宽度':'显示整页'}"`)+tool('plus','add','放大',zoom>=200)+
        '<i></i>'+tool('expand',viewer.classList.contains('full')?'shrink':'expand','切换大图')
    }
    function highlight(index) {
      active=index
      desk.querySelectorAll('[data-index]').forEach(element=>element.classList.toggle('lit',Number(element.dataset.index)===index))
      wire.style.display='none'
      const target=find(`.target[data-index="${index}"]`)
      const row=find(`.row[data-index="${index}"] .status`)||(index===selected&&find('.detail .status'))
      if(!target||!row||viewer.classList.contains('full')||innerWidth<960||popup.open)return
      const start=target.getBoundingClientRect(),end=row.getBoundingClientRect(),bounds=viewport.getBoundingClientRect()
      const startY=start.top+start.height/2,endY=end.top+end.height/2,mid=(start.right+end.left)/2
      if(startY<bounds.top||startY>bounds.bottom||start.right>bounds.right||start.right<bounds.left||endY<review.offsetTop||endY>innerHeight)return
      wire.style.display='block'
      wire.style.color=`var(--${items[index].tone})`
      wire.firstElementChild.setAttribute('d',`M${start.right} ${startY} C${mid} ${startY},${mid} ${endY},${end.left-6} ${endY}`)
      wire.querySelectorAll('circle').forEach((point,side)=>{
        point.setAttribute('cx',side?end.left-6:start.right)
        point.setAttribute('cy',side?endY:startY)
      })
    }
    function size(width=false) {
      if(!meta||!page)return
      const bounds=meta.pages[page-1]
      viewer.classList.remove('zooming')
      const fit=Math.min(viewport.clientHeight*bounds.width/bounds.height,innerWidth>=960?viewport.clientWidth-222:viewport.clientWidth*.89)
      viewer.classList.toggle('zooming',zoom>100||width)
      if(width)zoom=Math.min(200,Math.floor(viewport.clientWidth/fit*100))
      sheet.style.aspectRatio=`${bounds.width}/${bounds.height}`
      sheet.style.width=fit*zoom/100+'px'
      viewport.scrollLeft=(viewport.scrollWidth-viewport.clientWidth)/2
      if(zoom>100)find(`.target[data-index="${selected}"]`)?.scrollIntoView({block:'center',inline:'center'})
      controls()
      highlight(active??selected)
    }
    function targets() {
      const bounds=meta.pages[page-1]
      const scale=meta.default_dpi/72*100
      find('#targets').innerHTML=items.map(item=>(item.field?.widgets||[]).filter(widget=>widget.page===page).map(widget=>{
        const [left,top,right,bottom]=widget.rect
        return act('field:'+item.index,icon(item.tone,12),'target '+item.tone,`data-index="${item.index}" title="${esc(item.name)}" aria-label="${esc(item.name)}原文" style="left:${left*scale/bounds.width}%;top:${top*scale/bounds.height}%;width:${(right-left)*scale/bounds.width}%;height:${(bottom-top)*scale/bounds.height}%"`)
      }).join('')).join('')
    }
    async function draw(number) {
      if(!meta||!number||number>meta.page_count||number<1)return
      const ticket=++sequence
      if(page!==number||!objectUrl){
        const blob=await API.request(`${base}/preview/pages/${number}`,{raw:true})
        if(ticket!==sequence||revision!==state.revision)return
        if(objectUrl)URL.revokeObjectURL(objectUrl)
        page=number
        objectUrl=URL.createObjectURL(blob)
        image.src=objectUrl
        image.alt=`带水印的成品预览 · 第 ${page} 页`
        viewport.scrollTop=0
        targets()
      }
      size()
    }
    function overview() {
      selected=undefined
      highlight()
      const ticks=Array.from({length:43},(_,index)=>`<path transform="rotate(${index*6-126} 55 55)" d="M55 6v9" stroke="${index/42<score?'currentColor':'#dfe5f0'}"/>`).join('')
      const visible=ordered.filter(item=>filter==='all'?item.tone!=='green':item.tone===filter)
      const resolution=task.resolution.alert_level==='YELLOW'?`<span class="resolve">${icon('yellow',14)}归属待核对</span>`:''
      review.innerHTML=`<div class="overview"><div class="intro"><div>
        <div class="kicker"><b></b>${task.defaults_applied?'派生任务':task.status==='PARTIAL_SUCCESS'?'部分完成':'填表完成'}<i></i>${report.summary.total_fields??items.length} 个字段</div>
        <h1 title="${esc(template.template_key)}">${templateName}</h1>
        ${act('task',`<span>${esc(company?.display_name||task.company_id||'尚未绑定公司')}</span>`+resolution+icon('right',13),'plain company')}</div>
        ${act('checks',`<svg viewBox="0 0 110 95" stroke-width="3" stroke-linecap="round">${ticks}</svg><strong>${score??'—'}</strong><small>任务可信度</small>`,'gauge')}</div>
        <div class="tabs">${[['all','全部异常'],...Object.entries(levels)].map(([key,name])=>act('filter:'+key,
          (key==='all'?'':icon(key,16))+name+` <b>${key==='all'?(counts.RED||0)+(counts.YELLOW||0):counts[key.toUpperCase()]||0}</b>`,'tab '+key,`aria-pressed="${filter===key}"`)).join('')}</div>
        <div class="rows">${visible.map(item=>act('field:'+item.index,`${status(item.tone)}<span class="name">${esc(item.name)}<small>${esc(item.field_id)} · ${tiers[item.value_source_tier]}</small></span>
          <span class="value">${esc(item.output_value??'留空')}</span>${icon('right',17)}`,'row',`data-index="${item.index}"`)).join('')||'<div class="empty">本组没有字段</div>'}</div></div>`
      review.scrollTop=0
    }
    async function field(index) {
      selected=Number(index)
      const item=items[selected]
      const order=ordered.indexOf(item)
      const single=item.field?.field_paths.some(path=>path.startsWith('application.'))
      viewer.classList.remove('full')
      review.innerHTML=`<div class="detail"><div class="reel">${act('overview',icon('back')+'返回核对','plain')}<div>
        ${act('field:'+ordered[order-1]?.index,icon('left'),'tool',order?'':'disabled')}${order+1} / ${items.length}
        ${act('field:'+ordered[order+1]?.index,icon('right'),'tool',order===items.length-1?'disabled':'')}</div></div>
        <div class="fieldTitle">${status(item.tone)}<h2>${esc(item.name)}</h2><span class="${item.tone}">${levels[item.tone]}</span></div>
        <div class="answer">${esc(item.output_value??'留空')}${act('locate',icon('target',16)+esc(item.field_id),'plain')}</div>
        <p class="reason">${esc(item.reason||item.render_status)}</p>
        <div class="facts"><div>来源层级<strong>${tiers[item.value_source_tier]}</strong></div><div>置信度<strong>${item.confidence_score}</strong></div>
        <div>填表页码<strong>${item.field?.page||'—'}</strong></div></div>
        <div class="code">${esc(item.value_source_tier)}</div>
        ${single?note('单次任务参数，不写入公司 BASE 档案。'):''}
        ${item.pending_action?note(esc(item.pending_action),'yellow'):''}${conflicts(item.conflicts)}
        ${item.evidence.length?'<h3>原文证据</h3>'+evidence(item.evidence):''}
        ${item.inputs.length?details('推导输入',item.inputs):''}
        ${!single&&profile?link(profile,'打开来源档案 '+icon('arrow'),'edit'):''}</div>`
      review.scrollTop=0
      active=selected
      await draw(item.field?.page)
    }
    function issue() {
      const warnings=report.has_red_alerts?reds:[]
      pop('签发正式 PDF',(report.has_red_alerts?note(`含 ${warnings.length} 条红警，请逐条知悉后下载。`,'red'):'')+
        '<h3>下载用途 · 必选</h3>'+choices('pick:purpose',[['internal','内部复核'],['client','客户确认'],['submit','正式申报']])+
        warnings.map(item=>act('ack:'+item.index,`<i>${icon('check',14)}</i><span>${esc(item.name)}<small>${esc(item.reason||item.field_id)}</small></span>`,'ack',`role="checkbox" aria-checked="false"`)).join('')+
        '<p>签发将记录 PDF_DOWNLOAD_EXPORT，票据仅在限时内有效。</p>',act('sign','签发下载票据','primary'))
    }
    async function sign() {
      const purpose={internal:'内部复核',client:'客户确认',submit:'正式申报'}[picked('purpose')]
      if(!purpose)throw new Error('请选择下载用途')
      if(report.has_red_alerts&&(!reds.length||find('.ack[aria-checked=false]')))throw new Error('请逐条知悉红警')
      const ticket=await API.post(base+'/download',{purpose})
      if(revision!==state.revision||!popup.open)return
      if(!/^\/api\/v1\/downloads\/[\w-]+\?/.test(ticket.url)||ticket.has_red_alerts!==report.has_red_alerts)throw new Error('票据信息已变更，请重新核对')
      pop('下载票据已签发','<div class="ticket">'+icon('clock',30)+'<strong id="time"></strong>秒</div>'+line('用途',purpose)+line('文件摘要',ticket.sha256),act('download','下载正式 PDF','primary'))
      const tick=()=>{
        const seconds=Math.max(0,Math.ceil((Date.parse(ticket.expires_at)-Date.now())/1000))
        find('#time').textContent=seconds
        if(!seconds){clearInterval(clock);pop('票据已过期','<p>请重新选择用途并签发。</p>',act('issue','重新签发','primary'))}
      }
      clock=setInterval(tick,1000)
      tick()
      commands.download=async()=>{
        const pdf=await API.request(ticket.url.slice(7),{raw:true})
        if(await API.sha(pdf)!==ticket.sha256)throw new Error('PDF 摘要校验失败')
        if(revision!==state.revision||!popup.open)return
        const anchor=document.createElement('a')
        anchor.href=URL.createObjectURL(pdf)
        anchor.download=`Portside-${id}.pdf`
        anchor.click()
        setTimeout(()=>URL.revokeObjectURL(anchor.href),30000)
        popup.close()
        toast('文件已校验并交给浏览器下载')
      }
    }
    const actions={
      overview,field,issue,sign,
      ack:index=>{
        const checkbox=find(`[data-act="ack:${index}"]`)
        checkbox.setAttribute('aria-checked',checkbox.getAttribute('aria-checked')!=='true')
      },
      filter:key=>{filter=key;overview()},
      prev:()=>draw(page-1),next:()=>draw(page+1),
      plus:()=>{zoom=Math.min(200,zoom+25);size()},minus:()=>{zoom=Math.max(75,zoom-25);size()},
      fit:()=>{const width=zoom===100;zoom=100;size(width)},
      expand:()=>{viewer.classList.toggle('full');size()},
      locate:()=>draw(items[selected].field?.page),
      task:()=>pop('任务与归属',line('任务编号',id)+line('模板',template.template_key)+line('公司',company?.display_name||task.company_id)+
        line('归属方式',task.resolution.method)+line('档案版本',task.base_profile_version_id)+line('基准日期',task.as_of_date)+
        (task.source_task_id?link('fill/'+task.source_task_id,'查看原任务'):'')+details('渲染检查',task.render_check),
        link('job/'+id,'任务详情','ghost')+(profile?link(profile,'核对公司档案','primary'):'')),
      privacy:()=>pop('受保护的页图',note('服务端逐页生成水印图，翻页记录 PREVIEW_PAGE_VIEW。正式 PDF 需另行签发。')),
      checks:()=>pop('质检报告',line('任务可信度',score)+details('检查摘要',report.summary)+details('必填缺失',report.missing_required)+
        details('未覆盖文档',report.uncovered_documents)+conflicts(report.conflicts)+report.checks.map(check=>
          `<div class="source">${status(check.alert_level.toLowerCase())}<div>${esc(check.check_name)} · ${check.passed?'通过':'未通过'}<small>${esc(check.reason||check.ref_id)}</small></div></div>`).join('')),
      defaults:()=>pop('确认套用模板默认项？',note('仅为缺少证据的合规字段启用已配置的默认规则。将派生新任务，原任务与 BASE 档案保持不变。','yellow')+
        defaults.map(item=>details(item.name,item.field.default_rule)).join(''),act('close','取消','ghost')+act('derive','确认并派生新任务','primary')),
      derive:async()=>{const child=await API.post(base+'/apply-defaults',{confirmed:true});if(revision===state.revision)go('job/'+child.task_id)}
    }
    Object.assign(commands,actions)
    root.replaceChildren()
    root.hidden=true
    desk.hidden=false
    document.title=`${template.template_key} · Portside`
    find('#desk .profile span').innerHTML=icon('user')
    find('.task').innerHTML=short(id)+icon('down',14)
    find('.watermark').innerHTML=icon('shield',16)+'水印预览'
    find('#defaults').textContent=task.defaults_applied?'已套用默认项':'套用默认项'
    find('#defaults').disabled=task.defaults_applied||!can('OPERATOR')||!defaults.length
    find('#defaults').title=!defaults.length?'没有可套用的空白字段或已启用的模板规则':''
    find('#issue').innerHTML=icon('download')+'签发正式 PDF'
    find('#issue').disabled=!meta
    sheet.hidden=!meta
    find('#controls').hidden=!meta
    find('.watermark').hidden=!meta
    if(!meta)viewer.insertAdjacentHTML('beforeend','<div class="empty">当前任务尚无可用的 PDF</div>')
    listen(desk,'pointerover',event=>{
      const target=event.target.closest('[data-index]')
      highlight(target?Number(target.dataset.index):selected)
    })
    listen(window,'resize',()=>size())
    listen(viewport,'scroll',()=>highlight(active))
    listen(review,'scroll',()=>highlight(active))
    listen(window,'keydown',event=>{if(event.key==='Escape'&&!popup.open&&viewer.classList.contains('full'))actions.expand()})
    listen(popup,'close',()=>{clearInterval(clock);delete commands.download})
    Port.dispose=()=>{
      off.abort()
      clearInterval(clock)
      if(objectUrl)URL.revokeObjectURL(objectUrl)
      image.removeAttribute('src')
      viewer.classList.remove('full','zooming')
      viewer.querySelector('.empty')?.remove()
      review.replaceChildren()
      find('#targets').replaceChildren()
      find('.task').replaceChildren()
      wire.style.display='none'
      for(const key of [...Object.keys(actions),'download'])delete commands[key]
    }
    overview()
    await draw(1)
  }
})()
