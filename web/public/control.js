(() => {
  const {views,commands,state,act,link,tag,title,input,choices,search,tabs,bar,rows,heading,panel,note,pop,render,go,esc,line,short,value,requireText,picked,identifier,details,badge,privacy,choose,requestChoice,afterLoad,autoRefresh,done,busy}=Port
  const actions=(revision,handlers)=>afterLoad(revision,()=>{
    Object.assign(commands,handlers)
    Port.dispose=()=>Object.keys(handlers).forEach(key=>delete commands[key])
  })
  const date=text=>text?new Date(text).toLocaleString('zh-CN',{hour12:false}):'—'
  const edit=(id,label,payload)=>`<label class="entry">${label}<textarea spellcheck="false" id="${id}">${esc(JSON.stringify(payload,null,2))}</textarea></label>`
  const structured=id=>{
    try{return JSON.parse(value(id))}
    catch{find('#'+id).focus();throw new Error('请检查 JSON 格式')}
  }
  const templateStatus=item=>item.status==='PUBLISHED'?tag('已发布','green'):tag('草稿','gray')
  const filePicker=(id,label,types)=>input(id,label,'','',`type="file" accept="${types}"`)
  views.templates=async()=>{
    const items=await API.list('/templates')
    return heading('模板管理','导入可填写的 PDF，核对字段映射后发布版本。',act('importTemplate',icon('upload')+'导入模板','primary'))+
      bar(tabs([['all','全部模板'],['DRAFT','草稿'],['PUBLISHED','已发布']]),search())+
      rows(['模板','版本','页面','字段','状态'],'2.3fr .6fr .6fr .6fr .7fr',items.filter(item=>!state.tab||state.tab==='all'||item.status===state.tab).map(item=>[
        'mapping/'+item.template_id,title(esc(item.template_key),esc(item.template_id),'grid'),'v'+item.version_no,item.page_count??'—',item.field_count,templateStatus(item)]))
  }
  commands.importTemplate=()=>pop('导入 PDF 模板',input('templateKey','模板标识（不含空格）','Customs-Bond')+filePicker('pdf','空白表单','.pdf')+note('模板将经过结构检查，导入结果保留为草稿。'),act('sendTemplate','校验并导入','primary'))
  commands.sendTemplate=async()=>{
    const revision=state.revision
    const file=find('#pdf').files[0]
    if(!file)throw new Error('请选择 PDF 文件')
    const form=new FormData()
    const key=requireText('templateKey')
    if(/[\s/\\`;]|\.\.|\$\(|<script|javascript:|eval\(|exec\(/i.test(key))throw new Error('模板标识不能包含空格、路径或表达式')
    form.append('template_key',key)
    form.append('file',file)
    form.append('sha256',await API.sha(file))
    if(revision!==state.revision)return
    const result=await API.post('/templates',form)
    if(revision===state.revision)go(`job/${result.task_id}/mapping/${result.template_id}`)
  }
  views.mapping=async id=>{
    const revision=state.revision,base='/templates/'+id
    const [{data:item,etag},fields]=await Promise.all([API.request(base),API.list(base+'/fields')])
    const draft=item.status==='DRAFT'
    const headers={'If-Match':etag}
    actions(revision,{
      mapping:index=>{
        const field=fields[index]
        pop(esc(field.field_id),`<p>${esc(field.tu)}</p>`+line('页面 / 类型',`${field.page} / ${field.ft}`)+
          input('paths','字段路径（多项以逗号分隔）','company.legal_name',field.field_paths.join(', '))+
          input('transform','转换规则','identity',field.transform_id||'identity')+
          choices('pick:required',[['yes','必填'],['no','选填']],field.required?'yes':'no')+
          (field.default_rule?'<h3>允许任务按需套用默认规则</h3>'+choices('pick:default',[['off','关闭'],['on','启用']],field.default_rule.enabled?'on':'off'):'')+
          `<details><summary>转换参数与合规默认规则</summary>${edit('parameters','转换参数',field.parameters)}${edit('defaultRule','默认规则（null 表示关闭）',field.default_rule)}</details>`+
          (draft?choices('pick:mapping',[['APPROVED','批准映射'],['UNMAPPED','不映射']],field.mapping_status==='UNMAPPED'?'UNMAPPED':'APPROVED'):input('reason','纠正理由')+note('已发布版本保持不变，纠正后将生成新草稿。')),
          act('saveMapping:'+index,draft?'保存映射':'创建纠正草稿','primary'))
      },
      saveMapping:async index=>{
        const field=fields[index]
        const payload={field_paths:value('paths').split(',').map(path=>path.trim()).filter(Boolean),transform_id:requireText('transform'),parameters:structured('parameters'),
          required:picked('required')==='yes',default_rule:structured('defaultRule')}
        if(field.default_rule&&payload.default_rule)payload.default_rule.enabled=picked('default')==='on'
        if(draft){
          await API.request(`${base}/fields/${field.template_field_id}`,{method:'PATCH',headers,body:{...payload,mapping_status:requestChoice('mapping')}})
          if(state.revision===revision)render()
        }else{
          const next=await API.post(base+'/corrections',{...payload,template_field_id:field.template_field_id,reason:requireText('reason')},headers)
          if(state.revision===revision)go('mapping/'+next.template_id)
        }
      },
      publish:()=>pop('发布模板',line('模板',item.template_key)+line('字段数量',fields.length)+line('未批准字段',fields.filter(field=>field.mapping_status!=='APPROVED').length)+
        input('ruleVersion','规则版本','rules@1',item.rule_version)+note('发布后只能通过新草稿纠正映射。','yellow'),act('confirmPublish','确认发布','primary')),
      confirmPublish:async()=>{
        await API.post(base+'/publish',{rule_version:requireText('ruleVersion')},headers)
        if(revision===state.revision)render()
      }
    })
    return heading(esc(item.template_key),`v${item.version_no}　·　${item.page_count??'—'} 页　·　${item.field_count} 个字段　·　${esc(item.schema_version)}`,
      templateStatus(item)+(draft?act('publish','发布版本','primary'):''),['templates','模板管理'])+
      bar(tabs([['all','所有字段'],['PROPOSED','待批准'],['APPROVED','已批准'],['UNMAPPED','未映射']]),search('搜索字段或路径'))+
      rows(['字段','页码','数据来源','映射状态'],'2fr .38fr 1.4fr .7fr',fields.map((field,index)=>({field,index})).filter(({field})=>!state.tab||state.tab==='all'||state.tab===field.mapping_status)
        .map(({field,index})=>['!mapping:'+index,title(esc(field.tu||field.field_id),esc(field.field_id)+(field.required?' · 必填':'')),field.page,
          esc(field.field_paths.join(' · ')||'—'),tag(esc(field.mapping_status),field.mapping_status==='APPROVED'?'green':'gray')]))
  }
  const datasets=()=>API.list('/eval/datasets')
  views.datasets=async()=>{
    const list=await datasets()
    return heading('评测数据集','管理样本、金标与不可变的冻结版本。',act('addDataset',icon('add')+'新建数据集','primary'))+
      bar('<h2>数据集版本</h2>',search())+rows(['数据集','类型','版本','样本数','状态'],'2fr 1fr .6fr .6fr .7fr',list.map(item=>[
        'dataset/'+item.dataset_id,title(esc(item.dataset_key),esc(item.dataset_id),'layers'),esc(item.kind),'v'+item.version_no,item.sample_count,
        item.status==='FROZEN'?tag('已冻结','green'):tag('草稿','gray')]))
  }
  commands.addDataset=()=>pop('新建数据集',input('datasetKey','数据集名称')+choices('pick:kind',[['GOLDEN','金标'],['TEST','测试'],['SHADOW','影子']]),act('saveDataset','创建草稿','primary'))
  commands.saveDataset=async()=>{
    const item=await API.post('/eval/datasets',{dataset_key:requireText('datasetKey'),kind:requestChoice('kind')})
    go('dataset/'+item.dataset_id)
  }
  views.dataset=async id=>{
    const revision=state.revision,base='/eval/datasets/'+id
    const [list,samples]=await Promise.all([datasets(),API.list(base+'/samples')])
    const dataset=list.find(item=>item.dataset_id===id)
    if(!dataset)throw new Error('数据集不存在')
    actions(revision,{
      addSample:()=>pop('加入评测样本',input('ref','样本标识')+input('batch','批次编号')+input('template','模板编号（可选）')+
        choices('pick:split',[['HOLDOUT','保留'],['TRAIN','训练'],['CALIBRATION','校准'],['LIVE','在线']],'HOLDOUT')+
        '<h3>样本类型</h3>'+choices('pick:copy',[['source','源资料'],['redacted','脱敏副本']],'source')+
        filePicker('gold','金标 JSON','.json')+filePicker('gold_pdf','金标 PDF（可选）','.pdf'),act('saveSample','加入数据集','primary')),
      saveSample:async()=>{
        const form=new FormData()
        form.append('metadata',JSON.stringify({sample_ref:requireText('ref'),batch_id:identifier('batch'),template_id:value('template')||null,split:requestChoice('split'),tags:{redacted_copy:picked('copy')==='redacted'}}))
        for(const key of ['gold','gold_pdf']){
          const file=find('#'+key).files[0]
          if(file)form.append(key,file)
        }
        await API.post(base+'/samples',form)
        if(state.revision===revision)render()
      },
      sample:index=>{
        const item=samples[index]
        pop('样本记录',line('样本编号',item.sample_id)+line('批次编号',item.batch_id)+line('模板编号',item.template_id)+line('摘要',item.sample_hash)+line('复核审计编号',item.release_audit_id))
      },
      freeze:()=>pop('冻结当前版本',note(`将锁定 ${samples.length} 个样本。冻结后无法继续添加样本。`,'yellow'),act('confirmFreeze','确认冻结','primary')),
      confirmFreeze:async()=>{
        await API.post(base+'/freeze',{expected_sample_count:samples.length})
        if(state.revision===revision)render()
      }
    })
    return heading(esc(dataset.dataset_key),`v${dataset.version_no}　·　${esc(id)}`,dataset.status==='DRAFT'?act('addSample','加入样本','ghost')+act('freeze','冻结版本','primary',samples.length?'':'disabled'):tag('已冻结','green'),['datasets','数据集'])+
      bar(`<h2>${samples.length} 个样本</h2>`,search())+rows(['样本','分区','敏感度','金标','放行记录'],'2fr .7fr .7fr .5fr .8fr',samples.map((item,index)=>[
        '!sample:'+index,title(esc(item.sample_ref),esc(item.sample_id)),esc(item.split),privacy(item),item.has_gold?'有':'无',short(item.release_audit_id)]))
  }
  const runBase=kind=>`/eval/${kind}-runs`
  function dashboard(board) {
    if(!board.groups.length)return note('暂无可比的模型评分。完成评测后可在这里查看趋势。')
    const index=Number(state.tab)||0
    const group=board.groups[index]||board.groups[0]
    const points=board.items.filter(item=>item.total_score!==null&&
      ['purpose','eval_mode','coverage_strategy','parser_version','prompt_version','model_name'].every(key=>item[key]===group[key]))
      .sort((first,second)=>Date.parse(first.created_at)-Date.parse(second.created_at)).slice(-12)
    const chart=points.map((item,offset)=>({
      left:points.length===1?260:24+offset*472/(points.length-1),top:124-item.total_score,
      text:item.total_score,caption:`${date(item.created_at)} · ${item.total_score}`
    }))
    const trend=chart.length?`<svg viewBox="0 0 520 144" class="trend" role="img" aria-label="最近 ${chart.length} 次可比评分">
      <path d="M20 24h480M20 74h480M20 124h480" stroke="#c2d5ef" stroke-dasharray="4 5"/>
      <polyline points="${chart.map(item=>`${item.left},${item.top}`).join(' ')}" fill="none" stroke="#275cdd" stroke-width="2"/>
      ${chart.map(item=>`<g class="datum" tabindex="0" transform="translate(${item.left} ${item.top})"><title>${esc(item.caption)}</title><circle r="5" fill="white" stroke="#275cdd" stroke-width="2"/>
      <text class="reading" text-anchor="middle" y="-11">${item.text}</text></g>`).join('')}</svg>`:''
    return `<section class="summary"><div><div class="eyeline">${esc(group.purpose)} · ${esc(group.eval_mode)}</div>
      <h2>${esc(group.model_name)}　${group.latest_total_score??'—'}</h2><p>${esc(group.coverage_strategy)} · ${esc(group.prompt_version)} · ${esc(group.parser_version)}</p>
      <p>${group.run_count} 次运行　均分 ${group.avg_total_score??'—'}　最低 ${group.min_total_score??'—'}</p>
      ${board.groups.length>1?act('groups','切换对比组 '+icon('down',14)):''}</div>${trend}</section>`
  }
  const listRuns=async kind=>{
    const revision=state.revision
    const model=kind==='llm'
    const [runs,board]=await Promise.all([API.list(runBase(kind)),model?API.collect('/eval/llm-dashboard'):null])
    if(model)actions(revision,{groups:()=>pop('选择可比组',board.groups.map((group,index)=>act('tab:'+index,
      `${esc(group.model_name)} · ${esc(group.purpose)} · ${esc(group.eval_mode)} · ${esc(group.coverage_strategy)} · ${esc(group.parser_version)} · ${esc(group.prompt_version)}`,'dropdown')).join(''))})
    return heading(model?'模型评测':'解析评测',model?'查看可比模型组合与门禁结果。':'固定下游流程，对比不同解析器的表现。',act('addRun:'+kind,icon('add')+'新建评测','primary'))+
      (model?dashboard(board):'')+
      bar('<h2>评测记录</h2>',search())+rows(['任务','模式',model?'门禁':'解析器','状态'],'2fr .9fr 1fr .85fr',runs.map(item=>[
        (model?'report/':'compare/')+item.task_id,title(esc(item.task_id),date(item.created_at),'chart'),esc(item.mode),esc(model?item.gate_status:item.parser_versions.join(' · ')),badge(item.status)]))
  }
  views.parser=()=>listRuns('parser')
  views.models=()=>listRuns('llm')
  commands.addRun=async kind=>{
    const revision=state.revision,model=kind==='llm'
    const list=(await datasets()).filter(item=>item.status==='FROZEN')
    if(revision!==state.revision)return
    const pipeline={prompt_version:'',model_name:'',model_revision:'',template_id:'',rule_version:'',as_of_date:''}
    const matrix=[{parser_version:'local-cpu@1',prompt_version:'',model_name:'',purpose:'EXTRACT',parameters:{}}]
    pop(model?'新建模型评测':'新建解析评测',choices('pick:mode',model?[['REGRESSION','离线回归'],['ONLINE','在线 · 系统生成',true]]:[['BENCHMARK','基准测试'],['SHADOW','影子 · 未开放',true]],model?'REGRESSION':'BENCHMARK')+
      '<h3>冻结数据集</h3>'+(list.length?choose('dataset',list.map(item=>[item.dataset_id,`${esc(item.dataset_key)} · v${item.version_no}`])):note('暂无冻结数据集。'))+
      (model?input('baseline','基线任务编号（可选）'):input('versions','解析器版本（逗号分隔）','','local-cpu@1'))+
      edit('config',model?'模型矩阵':'固定流程',model?matrix:pipeline)+
      `<details><summary>预算与门禁</summary>${input('policy','门禁策略','','wave2-report-only@1')}${edit('budget','评测预算',{})}</details>`+
      note('请核实评测范围、服务与预算。外部裁判默认关闭。','yellow'),act('saveRun:'+kind,'提交评测','primary'))
  }
  commands.saveRun=async kind=>{
    const model=kind==='llm'
    const payload={mode:requestChoice('mode'),dataset_id:picked('dataset')||null,gate_policy:requireText('policy'),budget:structured('budget')}
    if(model)Object.assign(payload,{matrix:structured('config'),baseline_run_id:value('baseline')||null,allow_external_judge:false})
    else Object.assign(payload,{dataset_id:requestChoice('dataset'),parser_versions:requireText('versions').split(',').map(text=>text.trim()),fixed_pipeline:structured('config')})
    const result=await API.post(runBase(kind),payload)
    go((model?'report/':'compare/')+result.task_id)
  }
  const reportPage=async(kind,id)=>{
    const revision=state.revision,base=runBase(kind)+'/'+id,model=kind==='llm'
    const job=await API.get(base)
    const head=heading(model?'模型评测报告':'解析器对比',esc(id),badge(job.status)+link('job/'+id,'任务详情','ghost'),model?['models','模型评测']:['parser','解析评测'])
    if(busy(job))afterLoad(revision,autoRefresh)
    if(!done(job))return head+line('当前阶段',job.stage)+line('进度',`${job.completed_units} / ${job.total_units}`)+details('错误记录',job.errors)
    const [report,metrics]=await Promise.all([API.get(base+'/report'),API.list(base+(model?'/scores':'/metrics'))])
    const labels=model?['模型组合','规则','金标','裁判','总分']:['解析器','字符错误率','字段 F1','填表准确率','P95 毫秒']
    const keys=model?['combination_key','rule_score','golden_score','judge_score','total_score']:['parser_version','cer','field_f1','fill_accuracy','page_p95_ms']
    return head+`<section class="summary">${title(esc(report.gate_status),esc(report.gate_mode),'shield')}${line('总费用',report.total_cost+' '+report.currency)}${model?line('总分',report.total_score):''}</section>`+
      rows(labels,'2fr 1fr 1fr 1fr 1fr',report.items.map(item=>['',...keys.map(key=>esc(item[key]??'—'))]))+
      details('覆盖范围',report.coverage)+details('门禁原因',report.reasons)+details('对比明细',report.items)+details('分样本结果',metrics)
  }
  views.compare=id=>reportPage('parser',id)
  views.report=id=>reportPage('llm',id)
  const purposes=[['CLASSIFY','分类'],['EXTRACT','提取'],['MAP','映射'],['JUDGE','裁判']]
  views.release=async()=>{
    const data=await API.get('/eval/cutovers')
    return heading('版本切换','仅可依据通过门禁的离线报告审批，回滚目标需在已批准版本中。',act('rollback','回滚版本','ghost')+act('approve','审批切换','primary'))+
      rows(['用途','生效版本','模型','已批准版本数'],'1fr 2fr 1fr 1fr',purposes.map(([key,label])=>{
        const current=data.active_versions[key]
        return ['',label,esc(current?.version_id||'—'),esc(current?.model_name||'—'),data.approved_versions[key]?.length||0]
      }))+details('已批准版本',data.approved_versions)+details('切换记录',data.cutovers)+details('回滚记录',data.rollbacks)
  }
  commands.approve=()=>pop('审批切换',input('reportId','离线评测报告任务编号')+edit('candidate','候选版本',{version_id:'',parser_version:'',prompt_version:'',model_name:'',model_revision:'',rule_version:'',purpose:'EXTRACT',sensitivity_scope:'SENSITIVE'})+
    edit('rollbackTarget','回滚目标（可选）',null)+input('reason','审批理由')+note('审批将改变在线生效版本。','yellow'),act('deploy:approve','确认审批','primary'))
  commands.rollback=()=>pop('回滚版本',choices('pick:purpose',purposes)+input('versionId','已批准的目标版本编号')+input('reason','回滚理由')+note('确认后将更改在线生效版本。','yellow'),act('deploy:rollback','确认回滚','primary'))
  commands.deploy=async operation=>{
    const payload=operation==='approve'?{offline_report_task_id:identifier('reportId'),candidate_version:structured('candidate'),rollback_target:structured('rollbackTarget')}:
      {target_version_id:requireText('versionId'),purpose:requestChoice('purpose')}
    await API.post('/eval/cutovers/'+operation,{...payload,reason:requireText('reason')})
    render()
  }
  views.access=()=>heading('权限管理','按用户编号授权。管理员角色不授予业务明文或页图权限。')+
    `<div class="duo">${panel('新增授权','请核实用户、角色与公司范围。',input('userId','用户编号')+choices('pick:role',[['OPERATOR','操作员'],['REVIEWER','复核员'],['ADMIN','管理员']])+
      input('companyId','限定公司编号（留空为组织级）')+input('expires','到期时间（可选）','','','type="datetime-local"')+
      input('permissions','附加权限（逗号分隔）','例如 sensitive.download')+act('grant','核对授权','primary wide'))}
      ${panel('撤销授权','撤销会使目标账号的已有会话失效。',input('target','用户编号')+input('grantId','授权编号')+input('reason','撤销理由')+act('revoke','核对撤销','ghost wide'))}</div>`
  commands.grant=()=>pop('核对授权',line('用户',identifier('userId'))+line('角色',requestChoice('role'))+line('公司范围',value('companyId')||'组织级')+line('附加权限',value('permissions')||'无')+line('到期',value('expires')||'长期'),act('confirmGrant','确认授权','primary'))
  commands.confirmGrant=async()=>{
    const result=await API.post(`/users/${identifier('userId')}/roles`,{code:requestChoice('role'),company_id:value('companyId')||null,
      permissions:value('permissions').split(',').map(text=>text.trim()).filter(Boolean),expires_at:value('expires')?new Date(value('expires')).toISOString():null})
    pop('授权已记录',line('授权编号',result.grant_id)+note('请保留编号，以便日后撤销授权。'),act('retry','完成','primary'))
  }
  commands.revoke=()=>pop('核对撤销',line('用户',identifier('target'))+line('授权',identifier('grantId'))+line('原因',requireText('reason')),act('confirmRevoke','确认撤销','primary'))
  commands.confirmRevoke=async()=>{
    await API.post(`/users/${identifier('target')}/roles/${identifier('grantId')}/revoke`,{reason:requireText('reason')})
    render()
    toast('已撤销授权')
  }
  views.logs=async()=>{
    const revision=state.revision
    const entries=[]
    let cursor
    const fetchPage=async()=>{
      const {data,meta}=await API.request('/audit-logs?limit=100'+(cursor?'&cursor='+encodeURIComponent(cursor):''))
      entries.push(...data.items)
      cursor=meta.next_cursor
    }
    const ledger=()=>rows(['动作','操作人','时间','决策'],'1.5fr 1.5fr 1fr .5fr',entries.map((entry,index)=>['!audit:'+index,title(esc(entry.action),esc(entry.resource_type),'shield'),
      esc(entry.actor_id||'系统'),date(entry.created_at),tag(esc(entry.decision),entry.decision==='ALLOW'?'green':'red')]))+
      (cursor?act('moreLogs','加载更多记录','soft wide'):'')
    await fetchPage()
    actions(revision,{
      moreLogs:async()=>{
        await fetchPage()
        if(revision!==state.revision)return
        find('#logList').innerHTML=ledger()
        find('.finder input').dispatchEvent(new Event('input',{bubbles:true}))
      },
      audit:index=>{
        const entry=entries[index]
        pop('审计记录',line('审计编号',entry.audit_id)+line('请求编号',entry.request_id)+line('操作人',entry.actor_id)+line('资源编号',entry.resource_id)+line('操作',entry.action)+line('决策',entry.decision)+line('原因',entry.reason_code)+line('时间',date(entry.created_at)))
      }
    })
    return heading('审计日志','查询授权、预览、下载及版本变更记录。',act('retry',icon('retry')+'刷新','ghost'))+
      bar('<h2>操作记录</h2>',search('搜索已加载的记录'))+`<div id="logList">${ledger()}</div>`
  }
  Port.start()
})()
