const find = selector => document.querySelector(selector)
const icons = {
  right:'M9 5l7 7-7 7', left:'M15 5l-7 7 7 7', down:'M5 9l7 7 7-7',
  arrow:'M5 12h14m-6-6 6 6-6 6', back:'M19 12H5m6-6-6 6 6 6', open:'M5 19 18 6M7 6h11v11',
  add:'M5 12h14M12 5v14', minus:'M5 12h14', close:'M6 6l12 12M6 18 18 6',
  expand:'M3 9V3h6m6 0h6v6m0 6v6h-6M9 21H3v-6', shrink:'M9 3v6H3m12-6v6h6M3 15h6v6m6 0v-6h6',
  red:'M8 2h8l6 6v8l-6 6H8l-6-6V8zM12 7v6m0 3.5v.1',
  yellow:'M10.2 4a2.1 2.1 0 0 1 3.6 0l8 14a2 2 0 0 1-1.8 3H4a2 2 0 0 1-1.8-3zM12 9v4m0 4v.1',
  green:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M7.5 12l3 3 6-6',
  check:'M4 12l5 5L20 6', shield:'M12 2 3.5 5.5V11q0 7 8.5 11 8.5-4 8.5-11V5.5zM8 11l3 3 5-5',
  layers:'m12 3 10 5-10 5L2 8zM2 12l10 5 10-5M2 16l10 5 10-5',
  download:'M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5',
  file:'M5 2h9l5 5v15H5zM14 2v6h5M9 12h6m-6 4h4',
  clock:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 6v6l4 2',
  info:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 11v5m0-9v.2',
  target:'M9 3H3v6m0 6v6h6m6 0h6v-6m0-6V3h-6M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0'
}
const icon = (name,size=18) => `<svg width="${size}" height="${size}" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" fill="none" aria-hidden="true"><path d="${icons[name]}"/></svg>`
let toastTimer
function toast(text) {
  clearTimeout(toastTimer)
  find('#toast').textContent=text
  find('#toast').classList.add('show')
  toastTimer=setTimeout(()=>find('#toast').classList.remove('show'),4200)
}

const API = (() => {
  let access='', refreshing, epoch=0, session=''
  const csrf=()=>document.cookie.split('; ').find(value=>value.startsWith('apd_csrf_token='))?.slice(15)
  const clear=()=>{
    access=''
    session=''
    epoch++
    window.dispatchEvent(new Event('signedout'))
  }
  const messages={
    400:'请检查输入内容',401:'请重新登录',403:'当前账号无此操作权限',404:'记录不存在或无权查看',
    409:'当前状态不允许此操作，请刷新后重试',412:'版本已更新，请读取最新版并重新核对',
    415:'不支持此文件格式',422:'校验未通过',429:'请求过于频繁',503:'服务暂不可用'
  }
  async function refresh() {
    if (!csrf()) throw new Error('请重新登录')
    if(session&&session!==csrf())throw new Error('会话已变更，请重新登录')
    if (!refreshing) {
      const current=epoch
      refreshing=request('/auth/refresh',{method:'POST',body:{},anonymous:true})
        .then(({data})=>{
          if(current!==epoch)return
          access=data.access_token
          session=csrf()
        })
        .finally(()=>{refreshing=null})
    }
    return refreshing
  }
  async function request(path,options={}) {
    const {method='GET',body,anonymous=false,raw=false}=options
    const url=new URL('/api/v1'+path,location.origin)
    if(url.origin!==location.origin||!url.pathname.startsWith('/api/v1/')) throw new Error('接口路径无效')
    const headers=new Headers(options.headers)
    if(method!=='GET'&&!headers.has('Idempotency-Key')) headers.set('Idempotency-Key',crypto.randomUUID())
    if(path==='/auth/refresh'||path==='/auth/logout')headers.set('X-CSRF-Token',csrf()||'')
    const json=body!==undefined && !(body instanceof FormData || body instanceof Blob)
    if(json)headers.set('Content-Type','application/json')
    const start=epoch
    for (let attempt=0;attempt<2;attempt++) {
      const sent=access
      if(!anonymous) {
        if(!sent||start!==epoch)throw new Error('会话已结束')
        if(session!==csrf()){
          clear()
          throw new Error('会话已变更，请重新登录')
        }
        headers.set('Authorization','Bearer '+sent)
      }
      const response=await fetch(url,{method,headers,body:json?JSON.stringify(body):body,credentials:'same-origin',cache:'no-store',redirect:'error',signal:AbortSignal.timeout(90000)})
      if(start!==epoch)throw new DOMException('会话已变更','AbortError')
      if(response.status===401&&!anonymous){
        if(!attempt){
          try {if(sent===access)await refresh();continue}
          catch {if(start===epoch)clear()}
        } else clear()
      }
      if(response.ok&&raw)return response.blob()
      if(response.status===204)return {}
      const result=await response.json().catch(()=>null)
      if(!response.ok||!result){
        const code=result?.code||response.status
        const failure=new Error(`${response.status} · ${code} · ${messages[response.status]||'请求失败'}${result?.request_id?' · '+result.request_id.slice(0,8):''}`)
        failure.status=response.status
        throw failure
      }
      return {...result,etag:response.headers.get('ETag')}
    }
  }
  const get=async path=>(await request(path)).data
  const post=async(path,body,headers)=>(await request(path,{method:'POST',body,headers})).data
  async function collect(path) {
    const items=[]
    let first
    const query=new URLSearchParams(path.split('?')[1])
    const base=path.split('?')[0]
    query.set('limit','100')
    const seen=new Set()
    do {
      const {data,meta}=await request(base+'?'+query)
      first??=data
      items.push(...data.items)
      if(!meta?.next_cursor)break
      if(seen.has(meta.next_cursor))throw new Error('分页游标重复')
      seen.add(meta.next_cursor)
      query.set('cursor',meta.next_cursor)
    }while(true)
    return {...first,items}
  }
  const list=async path=>(await collect(path)).items
  async function login(subject,password) {
    const {data}=await request('/auth/login',{anonymous:true,method:'POST',body:{subject,password}})
    access=data.access_token
    session=csrf()
    if(!session){access='';throw new Error('无法建立安全会话，请检查 HTTPS 和 Cookie 配置')}
    return get('/me')
  }
  async function restore() {
    if(!csrf())return null
    await refresh()
    return get('/me')
  }
  async function logout() {
    if(!session||session!==csrf())return clear()
    try{await request('/auth/logout',{anonymous:true,method:'POST',body:{}})}
    catch(error){if(error.status!==401)throw error}
    clear()
  }
  async function sha(file) {
    const bytes=await crypto.subtle.digest('SHA-256',await file.arrayBuffer())
    return Array.from(new Uint8Array(bytes),byte=>byte.toString(16).padStart(2,'0')).join('')
  }
  return {request,get,post,list,collect,login,restore,logout,sha}
})()
