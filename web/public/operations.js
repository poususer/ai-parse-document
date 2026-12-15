(() => {
  const {views,commands,state,act,link,tag,picture,title,input,choices,search,tabs,bar,rows,heading,panel,note,pop,harbor,render,go,esc,line,short,can,value,requireText,picked,identifier,details,show,tiers,evidence,conflicts}=Port
  const names={PARSE:'资料解析',FILL:'智能填表',TEMPLATE_IMPORT:'模板导入',PARSER_EVAL:'解析评测',LLM_EVAL:'模型评测'}
  const statuses={QUEUED:'排队中',RUNNING:'处理中',SUCCEEDED:'已完成',PARTIAL_SUCCESS:'部分完成',FAILED:'失败',CANCELLED:'已取消',SEALED:'已封存',OPEN:'上传中',EXPIRED:'已过期',READY:'已上传',REJECTED:'已拒绝',UPLOADING:'上传中'}
  const busy=job=>['QUEUED','RUNNING'].includes(job.status)
  const done=job=>['SUCCEEDED','PARTIAL_SUCCESS'].includes(job.status)
  const badge=status=>tag(esc(statuses[status]||status),({SUCCEEDED:'green',READY:'green',FAILED:'red',PARTIAL_SUCCESS:'yellow',REJECTED:'red',CANCELLED:'gray'})[status])
  const privacy=item=>item.sensitivity_level==='SENSITIVE'?tag('敏感','yellow'):tag('非敏感','gray')
  const choose=(key,options,selected)=>`<div class="choiceList">${choices('pick:'+key,options,selected)}</div>`
  const batchIds=new Set()
  const companyList=()=>API.list('/companies')
  const companyOptions=companies=>companies.map(item=>[item.company_id,esc(item.display_name)+' · '+short(item.company_id)])
  const templateOptions=templates=>templates.map(item=>[item.template_id,`${esc(item.template_key)} · v${item.version_no}`])
  const published=()=>API.list('/templates?status=PUBLISHED')
  const sourceInput=()=>input('doc','证据文档编号')+input('page','页码','','1','type="number" min="1"')+input('snippet','原文摘录')
  const source=async()=>{
    const doc_id=identifier('doc'),page=Number(requireText('page')),evidence_snippet=requireText('snippet')
    if(!Number.isInteger(page)||page<1)throw new Error('请输入有效页码')
    const {artifact_id}=await API.get(`/documents/${doc_id}/pages/${page}`)
    return {doc_id,page,evidence_snippet,artifact_id}
  }
  const requestChoice=key=>{
    const selected=picked(key)
    if(!selected)throw new Error('请先完成选择')
    return selected
  }
  const buttonUpload=()=>can('OPERATOR')?link('upload',icon('upload')+'上传资料','primary'):''
  const afterLoad=(revision,fn)=>{if(state.revision===revision)Port.mounted=fn}
  const autoRefresh=()=>{
    const revision=state.revision
    const timer=setInterval(()=>{
      if(revision!==state.revision)return clearInterval(timer)
      if(!document.hidden&&!Port.popup.open&&!find('.finder input')?.value)render()
    },3500)
    Port.dispose=()=>clearInterval(timer)
  }
  const routeOf=job=>job.kind==='FILL'&&done(job)?'fill/'+job.task_id:'job/'+job.task_id
  Object.assign(Port,{badge,privacy,choose,templateOptions,requestChoice,afterLoad,autoRefresh,done,busy})
  window.addEventListener('signedout',()=>batchIds.clear())
  views.home=async()=>{
    const revision=state.revision
    const jobs=await API.list('/tasks')
    const running=jobs.filter(busy).length
    const visible=jobs.filter(job=>state.tab==='busy'?busy(job):state.tab==='attention'?['PARTIAL_SUCCESS','FAILED'].includes(job.status):true)
    if(running)afterLoad(revision,autoRefresh)
    return `<section class="banner">${harbor()}<div><div class="eyeline">PORTSIDE　 /　 OPERATIONS</div>
      <h1>任务中心</h1><p>当前有 <b>${running}</b> 个任务处理中，<b>${jobs.filter(job=>job.status==='PARTIAL_SUCCESS').length}</b> 个任务部分完成。</p>
      <div class="stack">${can('OPERATOR')?link('new',icon('add')+'新建填表','primary')+link('upload',icon('upload')+'上传资料','ghost'):link('reviews','进入复核队列','primary')}</div></div></section>`+
      bar(tabs([['all','全部任务'],['busy','处理中'],['attention','需要关注']]),search('搜索任务类型或编号')+act('retry',icon('retry'),'tool','aria-label="刷新"'))+
      rows(['任务','处理阶段','进度','状态'],'2fr 1fr 1fr 1fr',visible.map(job=>[routeOf(job),
        title(esc(names[job.kind]||job.kind),esc(job.task_id),job.kind==='FILL'?'file':'layers'),esc(job.stage),`${job.completed_units} / ${job.total_units}`,badge(job.status)]))
  }
  views.job=async(id,target,resource)=>{
    const revision=state.revision
    const job=await API.get('/tasks/'+id)
    if(busy(job))afterLoad(revision,autoRefresh)
    const destination={FILL:'fill/'+id,TEMPLATE_IMPORT:target==='mapping'&&resource?'mapping/'+resource:'templates',PARSER_EVAL:'compare/'+id,LLM_EVAL:'report/'+id,PARSE:target==='document'&&resource?'document/'+resource:'batches'}[job.kind]
    return heading(esc(names[job.kind]||job.kind),esc(id),done(job)&&destination?link(destination,'查看结果 '+icon('arrow'),'primary'):'',
      state.admin?['templates','管理控制台']:['home','任务中心'])+
      `<div class="duo">${panel('处理进度',busy(job)?'页面将自动更新。':'任务已结束。',`<div class="step">${picture(busy(job)?'clock':'layers')}<b>${esc(job.stage)}</b>${badge(job.status)}</div>`+
        line('已处理单元',`${job.completed_units} / ${job.total_units}`)+line('版本',job.revision)+
        (busy(job)&&!job.cancel_requested?act('cancelJob','取消任务','ghost wide'):'')+(job.cancel_requested?note('取消请求已提交。'):''))}
        ${panel('处理记录','',line('任务编号',job.task_id)+line('错误代码',job.error_code)+
        (job.errors.length?details('查看错误明细',job.errors):note('当前没有错误记录。')))}</div>`
  }
  commands.cancelJob=()=>pop('取消任务',input('reason','取消原因'),act('submitCancel','提交取消请求','primary'))
  commands.submitCancel=async()=>{
    await API.post(`/tasks/${state.args[0]}/cancel`,{reason:requireText('reason')})
    render()
  }
  views.batches=async()=>{
    const batches=await Promise.all([...batchIds].reverse().map(id=>API.get('/batches/'+id)))
    return heading('资料批次','显示本次登录中打开的批次。已有批次可通过完整编号找回。',act('lookup','按编号打开','ghost')+buttonUpload())+
      bar('<h2>本次会话</h2>',search('搜索批次或公司编号'))+
      rows(['资料批次','公司编号','文档','敏感度','状态'],'2fr 2fr .5fr .7fr .8fr',batches.map(batch=>['batch/'+batch.batch_id,title(esc(batch.batch_id),esc(batch.resolution.method),'folder'),
        esc(batch.company_id||'尚未绑定'),batch.documents.length,privacy(batch),badge(batch.status)]))
  }
  commands.lookup=()=>pop('打开批次',input('lookupId','批次编号'),act('openBatch','打开','primary'))
  commands.openBatch=()=>go('batch/'+identifier('lookupId'))
  const partSize=8*1024*1024
  const types={pdf:'application/pdf',png:'image/png',jpg:'image/jpeg',jpeg:'image/jpeg',txt:'text/plain',
    docx:'application/vnd.openxmlformats-officedocument.wordprocessingml.document',xlsx:'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}
  views.upload=async selected=>{
    if(!can('OPERATOR'))throw new Error('上传资料需要操作员权限')
    const revision=state.revision
    const companies=await companyList()
    afterLoad(revision,()=>{
      const drop=find('#drop'),picker=find('#files'),action=find('[data-act="upload"]')
      const files=[]
      const update=()=>{
        find('#fileList').innerHTML=files.map((file,index)=>`<div class="fileline">${icon('file')}<span>${esc(file.name)}</span><small>${(file.size/1048576).toFixed(2)} MB</small>${act('remove:'+index,icon('close',16),'tool','aria-label="移除"')}</div>`).join('')
        action.disabled=!files.length
      }
      const append=incoming=>{
        for(const file of incoming){
          if(!file.size||!Object.hasOwn(types,file.name.split('.').pop().toLowerCase())){toast('请检查文件格式及大小');continue}
          files.push(file)
        }
        update()
      }
      picker.onchange=()=>{append(picker.files);picker.value=''}
      drop.ondragover=event=>{event.preventDefault();drop.classList.add('over')}
      drop.ondragleave=()=>drop.classList.remove('over')
      drop.ondrop=event=>{event.preventDefault();drop.classList.remove('over');append(event.dataTransfer.files)}
      commands.remove=index=>{files.splice(Number(index),1);update()}
      commands.upload=async()=>{
        const route=requestChoice('route'),sensitivity_level=requestChoice('privacy'),company=requestChoice('company')
        if(route==='EXTERNAL'&&sensitivity_level!=='NON_SENSITIVE')throw new Error('敏感资料仅允许本地解析')
        const progress=find('#progress'),snapshot=files.slice()
        const guard=()=>{if(revision!==state.revision)throw new Error('已离开上传页')}
        progress.textContent='正在校验文件…'
        const documents=[]
        for(const file of snapshot)documents.push({client_ref:crypto.randomUUID(),filename:file.name,media_type:types[file.name.split('.').pop().toLowerCase()],
          size_bytes:file.size,part_count:Math.ceil(file.size/partSize),sha256:await API.sha(file)})
        guard()
        const batch=await API.post(company==='auto'?'/batches':`/companies/${company}/batches`,{sensitivity_level,documents})
        guard()
        batchIds.add(batch.batch_id)
        const base='/batches/'+batch.batch_id
        for(const [index,file] of snapshot.entries()){
          const manifest=documents[index]
          const {doc_id}=batch.documents.find(doc=>doc.client_ref===manifest.client_ref)
          const path=`${base}/documents/${doc_id}`
          for(let number=1;number<=manifest.part_count;number++){
            const start=(number-1)*batch.part_size_bytes,end=Math.min(start+batch.part_size_bytes,file.size)
            const chunk=file.slice(start,end)
            progress.textContent=`${index+1} / ${documents.length} 份资料 · 分片 ${number} / ${manifest.part_count}`
            const digest=await API.sha(chunk)
            guard()
            await API.request(`${path}/parts/${number}`,{method:'PUT',body:chunk,headers:{'Content-Type':'application/octet-stream','Content-Range':`bytes ${start}-${end-1}/${file.size}`,'X-Part-SHA256':digest}})
          }
          guard()
          await API.post(path+'/complete',{part_count:manifest.part_count,sha256:manifest.sha256})
        }
        guard()
        progress.textContent='正在封存并提交解析…'
        await API.post(base+'/seal',{route})
        guard()
        go('batch/'+batch.batch_id)
      }
      Port.dispose=()=>{delete commands.upload;delete commands.remove}
    })
    return heading('上传资料','同一批次的资料将一起用于解析与归属核对。','',['batches','资料批次'])+
      `<div class="duo upload">${panel('资料清单','PDF、PNG、JPG、TXT、DOCX、XLSX',`<div id="drop">${picture('upload')}<h3>拖入资料，或从本机选择</h3>
        <input type="file" hidden multiple id="files" accept=".pdf,.png,.jpg,.jpeg,.txt,.docx,.xlsx"><div class="stack">${act('pickFiles','选择文件','ghost')}</div></div><div id="fileList"></div>`)}
      ${panel('解析设置','请核实资料敏感度。外部解析会将资料发送至外部服务。',
        '<label>归属公司</label>'+choose('company',[['auto','根据资料自动识别'],...companyOptions(companies)],selected||'auto')+
        '<label>资料敏感度</label>'+choices('pick:privacy',[['SENSITIVE','敏感'],['NON_SENSITIVE','非敏感']],'SENSITIVE')+
        '<label>解析方式</label>'+choices('pick:route',[['LOCAL','本地解析'],['EXTERNAL','外部解析']],'LOCAL')+
        act('upload','上传并解析','primary wide','disabled')+'<p id="progress" role="status"></p>')}</div>`
  }
  commands.pickFiles=()=>find('#files').click()
  views.batch=async id=>{
    const revision=state.revision
    const batch=await API.get('/batches/'+id)
    const [companies,jobs]=await Promise.all([companyList(),Promise.all(batch.documents.map(doc=>doc.task_id?API.get('/tasks/'+doc.task_id):null))])
    if(state.revision!==revision)return
    batchIds.add(batch.batch_id)
    const company=companies.find(item=>item.company_id===batch.company_id)
    const active=jobs.some(job=>job&&busy(job))
    if(active)Port.mounted=autoRefresh
    const ready=batch.status==='SEALED'&&!active&&jobs.some(job=>job&&done(job))
    const resolve=can('REVIEWER')?act('resolve:'+batch.binding_revision,'核对归属','ghost'):''
    return heading('批次详情',esc(id),resolve+(ready&&can('OPERATOR')?link('new/batch/'+id,'新建填表','primary'):''),
      ['batches','资料批次'])+`<div class="brief">${title(esc(company?.display_name||'尚未绑定公司'),`${esc(batch.resolution.method)} · r${batch.binding_revision}`,'office')}${privacy(batch)}${badge(batch.status)}
        ${company?link('company/'+company.company_id,'公司档案 '+icon('open',14)):''}</div>`+
      (batch.resolution.alert_level?note('归属待核对，请复核名称与注册州。','yellow'):'')+
      bar('<h2>资料与解析</h2>',act('retry','刷新'))+
      rows(['文档','大小','接收分片','解析状态'],'2fr .7fr .7fr 1fr',batch.documents.map((doc,index)=>{
        const job=jobs[index]
        return [job?busy(job)?`job/${job.task_id}/document/${doc.doc_id}`:'document/'+doc.doc_id:'',title(esc(doc.media_type),esc(doc.doc_id)),
          `${(doc.size_bytes/1024).toFixed(1)} KB`,`${doc.received_parts.length} / ${doc.part_count}`,badge(job?.status||doc.upload_status)]
      }))
  }
  commands.resolve=async revision=>{
    const current=state.revision,companies=await companyList()
    if(state.revision!==current)return
    pop('核对批次归属',choices('pick:action',[['REBIND','重新绑定'],['MERGE','合并归属']])+
      '<h3>目标公司</h3>'+choose('destination',companyOptions(companies))+input('reason','裁决理由')+note('提交前请核实目标公司和操作类型。','yellow'),act('resolveSave:'+revision,'确认提交','primary'))
  }
  commands.resolveSave=async revision=>{
    await API.post(`/batches/${state.args[0]}/resolve-company`,{binding_revision:Number(revision),action:requestChoice('action'),reason:requireText('reason'),target_company_id:requestChoice('destination')})
    render()
  }
  views.document=async(id,number='1')=>{
    const revision=state.revision,base='/documents/'+id,page=Number(number)
    const parse=await API.get(base+'/parse')
    const meta=done(parse)?await API.get(base+'/preview'):null
    const count=meta?.page_count||parse.page_count||1
    if(!Number.isInteger(page)||page<1||page>count)throw new Error('页码超出范围')
    const failed=parse.failed_pages.some(item=>item.page===page)
    const [blob,content]=await Promise.all([meta?.preview_supported?API.request(`${base}/preview/pages/${page}`,{raw:true}):null,
      done(parse)&&!failed?API.get(`${base}/pages/${page}`):null])
    afterLoad(revision,()=>{
      if(busy(parse))autoRefresh()
      if(blob){
        const url=URL.createObjectURL(blob)
        find('#proof').src=url
        Port.dispose=()=>URL.revokeObjectURL(url)
      }
    })
    return heading('文档与原文证据',esc(id),can('OPERATOR')&&!busy(parse)?act('reparse:'+parse.task_id,'重新解析','ghost'):'',
      meta?['batch/'+meta.batch_id,'资料批次']:['batches','资料批次'])+`<div class="duo"><div class="folio">${blob?'<img id="proof" alt="文档水印预览">':note(esc(meta?.unsupported_reason||'暂无可用页图'))}
      <div class="stack">${page>1?link(`document/${id}/${page-1}`,icon('left'),'tool'):''}第 ${page} / ${count} 页${page<count?link(`document/${id}/${page+1}`,icon('right'),'tool'):''}</div></div>
      ${panel('解析结果',esc(parse.parser_version)+' · '+esc(parse.route),badge(parse.status)+link('job/'+parse.task_id,'查看任务','soft')+
        (parse.failed_pages.length?details('失败页',parse.failed_pages):'')+details('资料分类',parse.classifications)+
        (content?line('制品编号',content.artifact_id)+content.elements.map(item=>`<p>${esc(item.text)}</p>`).join('')+details('结构化内容',content):''))}</div>`
  }
  commands.reparse=task=>pop('重新解析',note('将使用本地解析器生成新任务。'),act('parseAgain:'+task,'提交','primary'))
  commands.parseAgain=async supersedes_task_id=>{
    const task=await API.post(`/documents/${state.args[0]}/parse-jobs`,{route:'LOCAL',supersedes_task_id})
    go(`job/${task.task_id}/document/${state.args[0]}`)
  }
  views.companies=async()=>{
    const companies=await companyList()
    return heading('公司档案','按授权范围读取 BASE 档案。单次申请参数与公司字段分开管理。',can('OPERATOR')?act('addCompany',icon('add')+'新建公司','primary'):'')+
      bar(`<h2>${companies.length} 家公司</h2>`,search())+rows(['公司','当前档案','状态'],'2fr 1.5fr .6fr',companies.map(item=>[
        'company/'+item.company_id,title(esc(item.display_name),esc(item.company_id),'office'),esc(item.active_profile_version_id||'—'),item.active_profile_version_id?tag('已建档','green'):tag('待建档','gray')]))
  }
  commands.addCompany=()=>pop('新建公司',input('displayName','公司名称')+input('externalRef','外部业务编号'),act('saveCompany','创建公司','primary'))
  commands.saveCompany=async()=>{
    const company=await API.post('/companies',{display_name:requireText('displayName'),external_ref:requireText('externalRef')})
    go('company/'+company.company_id)
  }
  views.company=async(id,version)=>{
    const revision=state.revision,base='/companies/'+id
    const company=(await companyList()).find(item=>item.company_id===id)
    if(!company)throw new Error('此公司不在当前授权范围内')
    const head=heading(esc(company.display_name),esc(id),can('OPERATOR')?link('upload/'+id,'上传资料','ghost'):'',['companies','公司档案'])
    if(!company.active_profile_version_id)return head+note('公司尚未建档。使用该公司资料批次完成首次填表后，可查看档案版本。')
    const [current,versions]=await Promise.all([API.request(base+'/profile'),API.list(base+'/profile-versions')])
    const selected=version||current.data.profile_version_id
    const fields=await API.list(`${base}/profile-versions/${selected}/fields`)
    afterLoad(revision,()=>{
      commands.inspect=index=>{
        const item=fields[index]
        const correctable=['CONFLICT','MISSING','LOW_CONFIDENCE'].includes(item.confirmation_status)||['RED','YELLOW'].includes(item.alert_level)
        pop(esc(item.field_path),line('原值',item.raw_value)+line('规范值',item.normalized_value)+line('来源',tiers[item.value_source_tier])+line('置信度',item.confidence_score)+line('确认状态',item.confirmation_status)+
          conflicts(item.conflicts)+evidence(item.evidence),correctable&&can('REVIEWER')&&current.data.profile_version_id===selected?act('correct:'+index,'纠正字段','primary'):'')
      }
      commands.correct=index=>{
        const item=fields[index]
        pop('纠正 BASE 字段',line('目标字段',item.field_path)+input('replacement','新值','',item.normalized_value)+input('reason','纠正理由')+
          sourceInput()+note('将生成新档案版本，既有填表任务保持不变。'),act('correctSave:'+index,'提交纠正','primary'))
        const first=item.evidence[0]
        if(first){find('#doc').value=first.doc_id;find('#page').value=first.page;find('#snippet').value=first.evidence_snippet||''}
      }
      commands.correctSave=async index=>{
        const body={base_profile_version_id:selected,profile_field_id:fields[index].profile_field_id,new_value:requireText('replacement'),reason:requireText('reason'),evidence:[await source()]}
        if(revision!==state.revision)return
        try{
          const next=await API.post(base+'/corrections',body,{'If-Match':current.etag})
          go(`company/${id}/${next.profile_version_id}`)
        }catch(error){
          if(error.status===412&&state.revision===revision&&find('#popup .modalActions')){
            find('#popup .modalActions').innerHTML=act('latestProfile','读取最新档案','primary')
          }
          throw error
        }
      }
      commands.latestProfile=()=>go('company/'+id)
      Port.dispose=()=>{delete commands.inspect;delete commands.correct;delete commands.correctSave;delete commands.latestProfile}
    })
    return head+`<div class="duo narrow">${panel('版本记录','历史版本仅供查询。',versions.map(item=>
      link(`company/${id}/${item.profile_version_id}`,`BASE v${item.version_no} · ${esc(item.as_of_date)}`,'dropdown'+(selected===item.profile_version_id?' on':''))+
      (item.batch_id?link('batch/'+item.batch_id,'来源批次 '+short(item.batch_id)):'')).join('')+
      (can('OPERATOR')?link('new/base/'+selected,'复用此版本填表','primary wide'):''))}
      <div>${bar('<h2>档案字段</h2>',search('搜索字段或值'))}${rows(['字段','值','核对状态'],'1.2fr 1fr .85fr',fields.map((item,index)=>['!inspect:'+index,esc(item.field_path),show(item.normalized_value??'—'),tag(esc(item.confirmation_status),item.alert_level.toLowerCase())]))}</div></div>`
  }
  views.library=async()=>{
    const templates=await published()
    return heading('模板库','已发布的表单及其版本。')+`<div class="catalog">${templates.map(item=>`<section><div class="mockSheet"><div class="miniPage"><b>Portside</b><small>${esc(item.mode)}</small>${'<i></i><s></s><s></s>'.repeat(3)}</div></div>
      <h2>${esc(item.template_key)}</h2><p>v${item.version_no}　·　${item.field_count} 个字段　·　${item.page_count} 页</p>${can('OPERATOR')?link('new/template/'+item.template_id,'使用此模板 '+icon('arrow'),'soft'):''}</section>`).join('')||note('暂无已发布的模板。')}</div>`
  }
  views.new=async(mode,selected)=>{
    if(!can('OPERATOR'))throw new Error('新建填表需要操作员权限')
    const [templates,companies]=await Promise.all([published(),companyList()])
    const versions=companies.filter(item=>item.active_profile_version_id).map(item=>[item.active_profile_version_id,esc(item.display_name)+' · '+short(item.active_profile_version_id)])
    if(mode==='base'&&!versions.some(([id])=>id===selected))versions.unshift([selected,'指定历史版本 · '+short(selected)])
    return heading('新建填表','选择一个已封存批次或已有档案版本。','',['home','任务中心'])+`<div class="duo">
      ${panel('填表依据','',choices('pick:mode',[['batch','资料批次'],['base','复用档案']],mode==='base'?'base':'batch')+
        `<div id="batchInput">${input('batchId','批次编号','请输入完整编号',mode==='batch'?selected:'')}${[...batchIds].map(id=>act('chooseBatch:'+id,esc(id),'dropdown')).join('')}</div>
        <div id="baseInput"><h3>选择公司版本</h3>${versions.length?choose('base',versions,mode==='base'?selected:null):note('暂无可用档案。')}</div>
        <h3>申请模板</h3>${templates.length?choose('template',templateOptions(templates),mode==='template'?selected:null):note('请先发布模板。')}`)}
      ${panel('本次申请','下列参数仅用于本次任务。默认项保持关闭。',input('asOf','基准日期（可选）','','','type="date"')+
        input('service','申请服务')+input('bond','保证金类型')+input('effective','生效日期','','','type="date"')+
        '<details><summary>补充上述参数的共同原文依据</summary>'+sourceInput()+'</details>'+act('createFill','开始填表 '+icon('arrow'),'primary wide'))}</div>`
  }
  commands.chooseBatch=id=>{find('#batchId').value=id}
  commands.createFill=async()=>{
    const revision=state.revision
    const body={template_id:requestChoice('template'),application:{}}
    if(picked('mode')==='base')body.base_profile_version_id=requestChoice('base')
    else body.batch_id=identifier('batchId')
    if(value('asOf'))body.as_of_date=value('asOf')
    const entries={service_requested:value('service'),bond_coverage:value('bond'),effective_date:value('effective')}
    const references=value('doc')||value('snippet')?[await source()]:[]
    for(const [path,text] of Object.entries(entries))if(text)body.application['application.'+path]={value:text,evidence:references}
    if(revision!==state.revision)return
    const task=await API.post('/fill-tasks',body)
    if(revision===state.revision)go('job/'+task.task_id)
  }
  views.reviews=async()=>{
    const companies=(await companyList()).filter(item=>item.active_profile_version_id)
    return heading('复核队列','进入授权公司核对字段，或按编号复核批次归属和样本。',act('lookup','核对批次','ghost')+act('reviewSample','复核脱敏样本','primary'))+
      bar('<h2>可复核档案</h2>',search())+rows(['公司','当前版本'],'2fr 1fr',companies.map(item=>['company/'+item.company_id,title(esc(item.display_name),esc(item.company_id),'office'),esc(item.active_profile_version_id)]))
  }
  commands.reviewSample=()=>pop('复核脱敏样本',input('datasetId','数据集编号')+input('sampleId','样本编号')+choices('pick:decision',[['APPROVE','批准'],['REJECT','驳回']])+input('reason','复核理由'),act('releaseSample','提交裁决','primary'))
  commands.releaseSample=async()=>{
    const result=await API.post(`/eval/datasets/${identifier('datasetId')}/samples/${identifier('sampleId')}/release`,{decision:requestChoice('decision'),reason:requireText('reason')})
    pop('裁决已记录',line('决定',result.decision)+line('审计编号',result.release_audit_id),act('close','完成','primary'))
  }
})()
