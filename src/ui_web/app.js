const $=id=>document.getElementById(id)
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;')
const modes=[{}, {image:'制作图片',character:'创建角色'}, {text_to_video:'文生视频',frames_to_video:'让图片动起来',ingredients_to_video:'素材参考'}]
const options=(list,value)=>Object.entries(Array.isArray(list)?Object.fromEntries(list.map(x=>[x,x])):list).map(([k,v])=>'<option value="'+esc(k)+'" '+(k===value?'selected':'')+'>'+esc(v)+'</option>').join('')
const paths={
 sidebar:'M5 4h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V6q0-2 2-2ZM9 4v16M5.8 8h.5m-.5 4h.5',
 cloud:'M7 19h11a4 4 0 0 0 .5-8A7 7 0 0 0 5 9.5 4.9 4.9 0 0 0 7 19Z',
 sync:'M20 4v6h-6M4 20v-6h6M20 10a8.2 8.2 0 0 0-15-2m-1 6a8.2 8.2 0 0 0 15 2',
 external:'M14 4h6v6m0-6L10 14M10 5H6q-2 0-2 2v11q0 2 2 2h11q2 0 2-2v-4',
 delete:'M4 6h16M9 6V3h6v3M6 6l1 14h10l1-14M10 10v6m4-6v6',
 paste:'M9 4H6q-2 0-2 2v13q0 2 2 2h12q2 0 2-2V6q0-2-2-2h-3M9 3h6v4H9ZM8 12h8m-8 4h6',
 zoom:'M10 7v6m-3-3h6m2.5 5.5L21 21M17.5 10a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0',
 plus:'M12 5v14M5 12h14', close:'M6 6l12 12M18 6L6 18',
 image:'M6 3h12q3 0 3 3v12q0 3-3 3H6q-3 0-3-3V6q0-3 3-3ZM3 17l5-5 4 4 4-5 5 6M10 8a1.5 1.5 0 1 1-3 0 1.5 1.5 0 1 1 3 0',
 video:'M5 5h9q2 0 2 2v10q0 2-2 2H5q-2 0-2-2V7q0-2 2-2ZM16 10l6-4v12l-6-4',
 star:'M12 2.5l3 6.2 6.8 1-4.9 4.8 1.2 6.8-6.1-3.2-6.1 3.2 1.2-6.8-4.9-4.8 6.8-1Z',
 moon:'M20.5 14A9 9 0 0 1 10 3a9 9 0 1 0 10.5 11Z',
 sun:'M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5',
 gear:'M10 2h4l.7 2.6 2.1 1.2 2.6-.6 2 3.5-1.9 2v2.6l1.9 2-2 3.5-2.6-.6-2.1 1.2L14 22h-4l-.7-2.6-2.1-1.2-2.6.6-2-3.5 1.9-2v-2.6l-1.9-2 2-3.5 2.6.6 2.1-1.2ZM15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0',
 import:'M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5',
 export:'M12 16V3m-5 5 5-5 5 5M4 14v6h16v-6',
 folder:'M3 6q0-2 2-2h5l3 3h6q2 0 2 2v9q0 2-2 2H5q-2 0-2-2ZM3 10h18',
 attach:'M20 11l-9 9A5.5 5.5 0 0 1 3 12l9-9a4 4 0 0 1 6 6l-9 9a2 2 0 0 1-3-3l9-9',
 retry:'M4 4v6h6M4 10a8.5 8.5 0 1 1 1 7',
 edit:'M4 16 16 4q1.5-1.5 3 0l1 1q1.5 1.5 0 3L8 20l-5 1ZM14 6l4 4',
 again:'M3 6h3c5 0 7 12 12 12h3m-3-3 3 3-3 3M3 18h3q2 0 4-3m4-6q2-3 4-3h3m-3-3 3 3-3 3',
 up:'M12 20V4m-7 7 7-7 7 7',down:'M12 4v16m-7-7 7 7 7-7',
 run:'M6 4v16l14-8Z',stop:'M5 5h14v14H5Z',check:'M4 12l5 5L20 6',
 warning:'M12 3 2 21h20ZM12 10v4m0 3v.2', scan:'M3 8V3h5m8 0h5v5M3 16v5h5m8 0h5v-5M3 12h18'
}
const icon=name=>'<svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"><path d="'+paths[name]+'"/></svg>'
const symbols={back:'edit',preview:'image',failed:'retry',rerun:'run',choose:'check',remove:'close'}
function btn(op,title,cls='',onlyIcon=false,disabled=false){
 const name=symbols[op]||op
 const glyph=paths[name]?icon(name):''
 return `<button data-op="${op}" class="${cls}" ${disabled?'disabled':''}
  ${onlyIcon?'aria-label="'+esc(title)+'" title="'+esc(title)+'"':''}>${glyph}${onlyIcon?'':esc(title)}</button>`
}
document.querySelectorAll('[data-icon]').forEach(el=>el.insertAdjacentHTML('afterbegin',icon(el.dataset.icon)))
const media=f=>'/media?project='+encodeURIComponent(state.name)+'&file='+encodeURIComponent(f)
 +'&profile_revision='+encodeURIComponent(state.auth.profile_revision)
let state,zone=1,timer,selectors,polling=false,revision=0,scanVersion=0,openingFlow=false,working=''
let pollTimer,lastSyncId=0,syncRefreshError=''
const pending=new Map()
let saveTimer,flushing
const locked=()=>!state?.auth||state.busy||state.syncing||!!working
const profileScope=()=>({profile:state.auth.profile,profile_revision:state.auth.profile_revision})
const sameProfile=auth=>state?.auth&&auth.profile===state.auth.profile&&auth.profile_revision===state.auth.profile_revision
function clearProfile(){
 ++scanVersion
 lastSyncId=0
 syncRefreshError=''
 $('drawer').close()
 $('modal').close()
 $('modal').replaceChildren()
 $('report').textContent=$('profile').value=''
 $('profiles').replaceChildren()
 $('adapt').replaceChildren()
 $('toast')?.remove()
 selectors=undefined
 zone=1
}
function toast(msg){
 const el=$('toast')||Object.assign(document.createElement('div'),{id:'toast'})
 ;(document.querySelector('dialog[open]')||document.body).append(el)
 el.hidden=false; el.textContent=msg; clearTimeout(timer);timer=setTimeout(()=>el.hidden=true,4200)
}
window.onunhandledrejection=e=>toast(e.reason.message)
async function request(url,body){
 let res
 try{res=await fetch(url,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})}
 catch{throw Error('无法连接本地服务，请重新打开 Flow Local Bridge')}
 const data=await res.json().catch(()=>null)
 if(!res.ok||!data){
  const detail=typeof data?.detail==='string'?data.detail.trim():''
  throw Error(detail||('本地服务未能完成操作（HTTP '+res.status+'）'))
 }
 return data
}
function renderLogin(auth){
 const button=$('login')
 const labels={
  connected:auth.display_name||'已连接 Flow',
  saved:auth.display_name?'已登录 · 待唤起':'已保存登录 · 待唤起',
  waiting_login:'请在浏览器完成登录',
  disconnected:'登录 Google Flow'
 }
 button.querySelector('span').textContent=openingFlow?'正在打开…':labels[auth.state]||labels.disconnected
 button.dataset.state=auth.state
 button.disabled=openingFlow||state.busy
 button.title=auth.state==='saved'?(auth.display_name?auth.display_name+' · ':'')+
  '登录态已保存在本地，关闭网页不会退出；点击打开 Flow，执行生成或同步时也会自动唤起':button.textContent
}
// 卡片只比较展示数据。后端回填去重索引时，保留播放器节点和播放位置。
function cardSignature(r){
 return JSON.stringify([r.id,r.zone,r.name,r.tag,r.star,r.prompt,r.mode,r.ratio,r.refs,
  r.status,r.error,r.chosen,r.local,r.versions.map(v=>[v.file,v.shot,v.prompt])])
}
async function refresh(force=false){
 const token=++revision
 let next
 try{next=await request('/studio')}
 catch(error){
  if(token!==revision)return
  if(state?.sync_progress)syncRefreshError=error.message
  throw error
 }
 if(token!==revision||(!force&&(working||pending.size||flushing)))return
 if(!next.auth||!Array.isArray(next.rows))throw Error('工作台状态尚未就绪，请稍后再试')
 const previous=state,switched=previous&&!sameProfile(next.auth)
 if(switched)clearProfile()
 const sameProject=previous&&!switched&&previous.name===next.name&&previous.remote_id===next.remote_id
 if(!sameProject)syncRefreshError=''
 const samePrefix=sameProject&&previous.rows.length<=next.rows.length&&
  previous.rows.every((r,i)=>cardSignature(r)===cardSignature(next.rows[i]))
 const changed=force||!samePrefix||previous.rows.length!==next.rows.length||
  ['busy','syncing','order','title','project_list','notice'].some(
  k=>JSON.stringify(next[k])!==JSON.stringify(state[k]))
 state=next
 const result=next.sync_result
 const completed=result&&result.id>lastSyncId&&!next.syncing&&next.source==='flow'&&
  result.project===next.name&&result.profile_revision===next.auth.profile_revision&&
  next.remote_profile===next.auth.profile
 if(completed)lastSyncId=result.id
 const report=completed&&sameProject
 const oldZone=zone
 if(report)showSyncedMedia(result)
 else if(sameProject&&next.syncing&&next.sync_progress&&
         !previous.sync_progress?.saved_images&&!previous.sync_progress?.saved_videos)showSyncedMedia(next.sync_progress)
 if(changed||zone!==oldZone){
  // 同步仅追加素材。保留已在播放的视频节点，避免每次入库都重置播放位置。
  const append=samePrefix&&zone===oldZone&&(previous.syncing||(!working&&!previous.busy&&!next.busy))&&
   JSON.stringify(previous.order)===JSON.stringify(next.order)
  render(append)
 }
 else renderStatus()
 if(report)reportSync(result)
 if(next.syncing&&!polling)schedulePoll()
}
function queueEdit(id,fields){
 if(locked())return
 ++revision
 const row=state.rows.find(r=>r.id===id)
 Object.assign(row,fields)
 pending.set(id,{...pending.get(id),...fields})
 $('saveState').textContent='正在保存…'
 clearTimeout(saveTimer)
 saveTimer=setTimeout(saveEdits,400)
 refreshRunButtons()
}
async function saveEdits(){
 clearTimeout(saveTimer)
 if(flushing)return flushing.then(saveEdits)
 if(!pending.size)return
 flushing=(async()=>{
  while(pending.size){
   const [id,fields]=pending.entries().next().value
   await request('/studio',{project:state.name,...profileScope(),op:'edit',id,...fields})
   if(pending.get(id)===fields)pending.delete(id)
  }
  $('saveState').textContent='已保存'
 })()
 try{await flushing}
 catch(error){$('saveState').textContent='保存失败';throw error}
 finally{flushing=null}
}
async function act(op,fields={}){
 if(working||!state)return
 working=op
 ++revision
 const previousResult=lastSyncId
 const cmd={project:state.name,...profileScope(),zone,op,...fields}
 lockControls()
 renderStatus()
 try{
  await saveEdits()
  if(op==='sync_projects'||op==='sync_project_media')return await syncFlow(cmd)
  const result=await request('/studio',cmd)
  if(op==='create'||op==='select')zone=1
  await refresh(true)
  return result
 }catch(error){
  if(!pending.size)await refresh(true).catch(()=>{}) // 保留原操作的失败原因
  if(op==='sync_projects'||op==='sync_project_media'||op==='stop_sync'){
   // 请求与最后一项完成可能同时发生，保留刚收到的最终计数。
   if(sameProfile(cmd)&&previousResult===lastSyncId)toast(error.message)
   return
  }
  throw error
 }finally{
  working=''
  lockControls()
  renderStatus()
 }
}
function view(n){
 if(!state||working)return
 zone=n
 render()
 $('workspace').scrollTop=0
}
function stoppableSyncId(){
 const progress=state?.syncing&&state.sync_progress
 return progress&&!progress.stopping&&Number.isSafeInteger(progress.id)&&progress.id>0?progress.id:null
}
function renderStatus(){
 renderLogin(state.auth)
 $('login').disabled=openingFlow||locked()
 const progress=state.syncing&&state.sync_progress
 const syncing=working==='sync_projects'||working==='sync_project_media'||state.syncing
 $('actions').hidden=!!syncing
 $('stopSync').hidden=!progress
 $('stopSync').disabled=!!working||stoppableSyncId()===null
 $('progress').textContent=progress?(progress.stopping?'本条完成后停止同步':
  progress.total?`同步素材 ${progress.current} / ${progress.total} · 新增 ${progress.saved_images+progress.saved_videos}`:'正在检查素材…'):
  syncing?'同步中…':state.busy?(state.stopping?'本条完成后停止':state.wait?'冷却 '+state.wait+' 秒':'正在生成…'):''
 $('sync').classList.toggle('rotating',working==='sync_projects')
 $('syncMedia').classList.toggle('rotating',!!progress||working==='sync_project_media')
 $('notice').textContent=state.notice||''
 $('notice').hidden=!state.notice
}
function sidebar(){
 const projects=state.project_list||state.projects.map(name=>({name,source:'local',images:0,videos:0}))
 $('projects').innerHTML=['flow','local'].map(source=>{
  const items=projects.filter(item=>item.source===source)
  if(!items.length)return ''
  const cloud=source==='flow'
  return `<section><h3>${cloud?'Flow 项目':'本地项目'} <span>${items.length}</span></h3>`+items.map(p=>{
   const title=esc(p.title||p.name)
   return `<button data-project="${esc(p.name)}" title="${title}" aria-current="${state.name===p.name}">
    ${icon(cloud?'cloud':'folder')}<span><strong>${title}</strong><small>${p.images} 素材 · ${p.videos} 镜头</small></span>
   </button>`
  }).join('')+'</section>'
 }).join('')||'<p>新建项目，或从 Flow 同步已有项目。</p>'
 const title=document.querySelector('h1')
 title.textContent=state.title||state.name||'创作工作台'
 title.title=title.textContent
 $('syncMedia').hidden=$('openProject').hidden=!state.name||state.source!=='flow'
}
function refreshRunButtons(){
 const rows=state.rows.filter(r=>r.zone===zone)
 for(const r of rows){
  const button=$(r.id)?.querySelector('[data-op=rerun]')
  if(button)button.disabled=locked()||!r.prompt.trim()
 }
 const eligible=status=>rows.some(r=>r.status===status&&r.prompt.trim()&&(status!=='pending'||!r.error))
 for(const el of $('actions').querySelectorAll('button')){
  const op=el.dataset.op
  if(op==='stop')el.disabled=!!working||state.stopping
  else el.disabled=locked()||(op==='export'?!state.order.length:!eligible(op==='failed'?'failed':'pending'))
 }
}
function lockControls(){
 const disabled=locked()
 document.querySelectorAll('#projects button,#new,#sync,#syncMedia,#openProject,#addBar button,#settings,#cards input,#cards textarea,#cards select,#cards button').forEach(b=>{
  b.disabled=disabled&&!['preview','zoom'].includes(b.dataset.op)
 })
 refreshRunButtons()
}
function render(append=false){
 sidebar()
 document.querySelectorAll('nav button').forEach(b=>{
  b.classList.toggle('active',+b.dataset.zone===zone)
  b.setAttribute('aria-pressed',+b.dataset.zone===zone)
 })
 $('sectionTitle').textContent=['','图片素材','视频生成','选片'][zone]
 $('addBar').hidden=zone===3||!state.name
 $('add').querySelector('span').textContent=zone===1?'添加图片素材':'添加视频镜头'
 $('import').hidden=zone!==1
 let rows=state.rows.filter(r=>r.zone===Math.min(zone,2))
 const order=state.order
 if(zone===3)rows=rows.filter(r=>r.versions.length).sort((a,b)=>(order.indexOf(a.id)+1||Infinity)-(order.indexOf(b.id)+1||Infinity))
 const failed=rows.filter(r=>r.status==='failed').length
 $('count').textContent=zone===3?'已选 '+order.length+' / '+rows.length+' 个镜头':rows.length+' 条 · '+rows.filter(r=>r.status==='done').length+' 已完成'+(failed?' · '+failed+' 失败':'')
 if(!pending.size)$('saveState').textContent=''
 $('actions').innerHTML=!state.name?'':state.busy?btn('stop','安全停止'):zone===3?btn('export','一键导出已选片段','primary'):btn('failed','重跑失败项')+btn('run','开始批量生成','primary')
 const emptyTitle=!state.name?'从一个项目开始':['','还没有图片素材','还没有镜头','等待第一版成片'][zone]
 const cloud=state.name&&state.source==='flow'
 const hint=!state.name?'从边栏选择、新建项目，或同步 Flow 中的项目。':cloud?'一键从 Flow 拉取此项目已有的图片与视频。':
  ['','在下方添加素材，或直接导入本地图片。','在下方添加镜头，填写提示词并挂载素材。','生成或同步视频后，在这里对比版本、选片和排序。'][zone]
 const cards=$('cards')
 if(append&&cards.firstElementChild?.tagName==='ARTICLE'&&cards.childElementCount<=rows.length){
  cards.insertAdjacentHTML('beforeend',rows.slice(cards.childElementCount).map(card).join(''))
 }else cards.innerHTML=rows.map(card).join('')||`<div class="empty"><div>${icon(!state.name?'folder':['','image','video','star'][zone])}</div>
  <h2>${emptyTitle}</h2><p>${hint}</p>${cloud?btn('sync','同步此项目已有素材','primary'):''}</div>`
 lockControls()
 renderStatus()
}
function gallery(r){
 if(!r.versions.length)return `<div class="placeholder">${icon(zone===1?'image':'video')}<span>${zone===1?'生成的图片会显示在这里':'视频生成后可在这里播放'}</span></div>`
 return `<div class="versions ${zone===3?'compare':r.versions.length===1?'single':''}">`+r.versions.map((v,i)=>{
  const selected=r.chosen===i
  const preview=zone===1?`<button class="art" data-op="zoom" aria-label="放大预览 v${i+1}"><img loading="lazy" alt="图片版本 ${i+1}" src="${media(v.file)}">${icon('zoom')}</button>`:
   `<video controls playsinline preload="metadata" ${v.shot?'poster="'+media(v.shot)+'"':''} src="${media(v.file)}"></video>`
  return `<figure class="${selected?'selected':''}" data-index="${i}">${preview}
   <div class="between"><b>v${i+1}</b>${v.shot?btn('preview','留档截图','',zone===3):''}
   ${zone===3?btn('choose',selected?'已选用':'选用此版'):''}</div>
   ${zone===3?'<small title="'+esc(v.prompt)+'">'+esc(v.prompt||'已同步视频')+'</small>':''}</figure>`
 }).join('')+'</div>'
}
function card(r){
 const status={done:'已完成',running:'生成中',failed:'失败',pending:'待生成'}
 const key=`<b class="task-id">${esc(r.id)}</b>`
 if(zone===3){
  const rank=state.order.indexOf(r.id)
  const order=rank<0?'':`<b class="rank">第 ${rank+1} 段</b>${btn('up','上移','quiet',true)}${btn('down','下移','quiet',true)}`
  return `<article id="${esc(r.id)}"><div class="between"><div>${key}${order}</div>${btn('back','打回改词')}</div>${gallery(r)}</article>`
 }
 const star=zone===1?btn('star',r.star?'取消收藏':'收藏',r.star?'circle star':'circle quiet',true):''
 const mode=`<select data-field="mode" aria-label="生成方式">${options(modes[zone],r.mode)}</select>`
 const params=zone===1?`<input data-field="name" aria-label="素材名" placeholder="素材名" maxlength="40" value="${esc(r.name)}">
  <select data-field="tag" aria-label="分类">${options(['人物定妆','场景','道具','其他'],r.tag)}</select>${mode}`:
  `${mode}<select data-field="ratio" aria-label="画幅">${options(['16:9','9:16'],r.ratio)}</select>${btn('attach','挂载素材')}`
 const refs=r.refs.map((file,i)=>{
  const label=r.mode==='frames_to_video'?['首帧','尾帧'][i]||'超出':'参考'
  return `<button data-op="remove" data-index="${i}" aria-label="移除${label}"><img alt="" src="${media(file)}">${label}${icon('close')}</button>`
 }).join('')
 const action={done:'再抽一版',running:'生成中…',failed:'重试',pending:'生成'}[r.status]
 const hint=r.local?'填写新提示词可再生成一版':zone===1?'描述主体、场景、光线与风格…':'描述镜头运动、动作和画面变化…'
 return `<article class="split" id="${esc(r.id)}">
  <div class="editor">
   <div class="between"><div>${key}<small class="badge ${r.status}">${status[r.status]}</small></div>
    <div>${star}${btn('delete','删除任务','circle quiet',true)}</div></div>
   <div class="params">${params}</div>${refs?'<div class="refs">'+refs+'</div>':''}
   <textarea rows="3" data-field="prompt" aria-label="${esc(r.id)} 提示词" placeholder="${hint}">${esc(r.prompt)}</textarea>
   ${r.error?'<div class="error">'+icon('warning')+esc(r.error)+'</div>':''}
   <div class="between bottom">${btn('rerun',action,'primary')}<small>${r.versions.length?'共 '+r.versions.length+' 个版本':''}</small></div>
  </div>${gallery(r)}</article>`
}
function modal(title,content,confirm){
 $('modal').innerHTML='<h2 id="modalTitle">'+title+'</h2>'+content+'<div class="tools"><button id="close">关闭</button>'+(confirm?'<button class="primary" id="confirm">确定</button>':'')+'</div>'
 $('close').onclick=()=>$('modal').close()
 if(confirm)$('confirm').onclick=async e=>{
  const button=e.currentTarget
  button.disabled=true
  try{await confirm();$('modal').close()}
  finally{button.disabled=false}
 }
 $('modal').showModal()
}
$('new').onclick=()=>!locked()&&modal('新建项目','<input id="name" placeholder="项目名" maxlength="60">',()=>switchProject('create',$('name').value.trim()))
async function switchProject(op,name){
 if(await act(op,{name}))$('workspace').scrollTop=0
}
$('projects').onclick=e=>{
 const button=e.target.closest('[data-project]')
 if(!locked()&&button&&button.dataset.project!==state.name)return switchProject('select',button.dataset.project)
}
function collapse(hidden){
 $('sidebar').hidden=hidden
 $('expand').hidden=!hidden
 document.body.classList.toggle('collapsed',hidden)
}
$('collapse').onclick=()=>collapse(true)
$('expand').onclick=()=>collapse(false)
function showSyncedMedia(result){
 if(!result.saved_images&&!result.saved_videos)return
 const visible=zone===3?state.rows.some(r=>r.zone===2&&r.versions.length):state.rows.some(r=>r.zone===zone)
 if(visible)return
 const next=result.saved_images?1:2
 if(state.rows.some(r=>r.zone===next)){
  zone=next
  $('workspace').scrollTop=0
 }
}
function reportSync(result){
 const counts=`当前项目新增 ${result.saved_images} 张图片、${result.saved_videos} 个视频，跳过 ${result.skipped} 项，失败 ${result.failed} 项。`
 const status=result.error?result.error+'。':result.stopped?'已停止同步。':''
 const refreshNote=syncRefreshError?`刷新界面失败（${syncRefreshError}），已重新获取已保存的入库结果。`:''
 syncRefreshError=''
 toast(status+counts+(refreshNote||`每次最多检查 ${result.limit} 项。`))
}
async function syncFlow(cmd){
 let target=state
 const current=()=>state.name===target.name&&state.source==='flow'&&state.remote_id===target.remote_id&&
  state.remote_profile===cmd.profile
 if(cmd.op==='sync_projects'){
  const list=await request('/studio',cmd)
  const summary=`已同步 ${list.found} 个项目（新增 ${list.added} 个）`
  await refresh(true)
  if(!sameProfile(cmd))return
  if(state.name!==cmd.project||state.source!==target.source||state.busy||state.syncing)throw Error('项目已切换或正忙，请稍后手动同步素材')
  const syncedIds=Array.isArray(list.synced_ids)?list.synced_ids:[]
  if(target.name&&target.source==='flow'){
   if(!list.found||!syncedIds.includes(target.remote_id)){
    return toast(summary+'。当前选中的项目未在本次同步列表中，已保留当前选择。请切换项目或手动点「同步素材」。')
   }
  }else{
   if(!list.found)return toast('未找到可见的 Flow 项目，请确认已登录')
   // 本地列表包含缓存且按标题排序，只按本次云端返回的顺序选中第一个命中项。
   target=syncedIds.map(id=>state.project_list?.find(p=>p.source==='flow'&&
    p.remote_profile===cmd.profile&&p.remote_id===id)).find(Boolean)
   if(!target)throw Error('请从本次同步的 Flow 项目中选择一个项目')
   await request('/studio',{...cmd,op:'select',name:target.name})
   zone=1
   await refresh(true)
   if(!sameProfile(cmd))return
   $('workspace').scrollTop=0
  }
  if(!current()||state.busy||state.syncing)throw Error('当前项目已变更或正忙，请重新选择后同步素材')
  return toast(summary+'；点击顶部或页面中的「同步素材」可按需拉取图片与视频。')
 }
 if(!target.name||!current()||state.busy||state.syncing)throw Error('当前项目已变更或正忙，请重新选择后同步素材')
 const started=await request('/studio',cmd)
 if(!sameProfile(cmd)||!current())return
 if(!started.started)throw Error('未能开始同步素材，请稍后重试')
 syncRefreshError=''
 state={...state,syncing:true,sync_progress:{current:0,total:0,saved_images:0,saved_videos:0}}
 schedulePoll()
 try{await refresh(true)}
 catch{await refresh(true)} // 只重试状态查询，绝不重发下载请求。
}
$('sync').onclick=()=>{if(!locked())return act('sync_projects')}
$('stopSync').disabled=true
$('stopSync').onclick=()=>{
 const sync_id=stoppableSyncId()
 if(!working&&sync_id!==null)return act('stop_sync',{sync_id})
}
function syncMedia(){
 if(!locked()&&state.name&&state.source==='flow')return act('sync_project_media')
}
$('syncMedia').onclick=syncMedia
$('openProject').onclick=()=>act('open_project')
document.querySelector('nav').onclick=e=>{const tab=e.target.closest('[data-zone]');if(tab)view(+tab.dataset.zone)}
function focusRow(id){
 const row=$(id)
 row.querySelector('textarea').focus({preventScroll:true})
 row.scrollIntoView({block:'center'})
}
$('add').onclick=async()=>{
 if(await act('add_blank'))focusRow(state.rows.at(-1).id)
}
$('paste').onclick=()=>{
 if(locked())return
 modal('批量粘贴多行',`<p>每行添加一条任务，自动跳过空行。按 Ctrl + Enter 确认。</p>
  <textarea id="lines" aria-label="批量提示词" rows="7" placeholder="在这里粘贴提示词…"></textarea>
  <div class="row"><select id="mode" aria-label="批量生成方式">${options(modes[zone])}</select>
  <select id="ratio" aria-label="批量画幅" ${zone===1?'hidden':''}>${options(['16:9','9:16'])}</select></div>`,
  ()=>act('add',{prompt:$('lines').value,mode:$('mode').value,ratio:$('ratio').value}))
 $('lines').focus()
 $('lines').onkeydown=e=>{
  if(e.ctrlKey&&e.key==='Enter'&&!e.isComposing){
   e.preventDefault()
   if(!e.repeat)$('confirm').click()
  }
 }
}
$('import').onclick=()=>{if(!locked())$('files').click()}
$('files').onchange=async()=>{
 if(locked())return
 const {name:project,auth}=state
 const files=[...$('files').files];$('files').value=''
 for(const f of files){
  const content=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result.split(',')[1]);reader.onerror=reject;reader.readAsDataURL(f)})
  if(!sameProfile(auth)||state.name!==project||locked())return toast('项目已切换或正忙，剩余图片未导入')
  await act('import',{name:f.name,content})
 }
}
$('actions').onclick=async e=>{
 if(!state)return
 const op=e.target.closest('button')?.dataset.op
 if(op==='failed')return confirmRetry(()=>act('run',{failed:true}))
 if(op)await act(op)
}
function attach(r){
 const images=state.rows.filter(x=>x.zone===1).flatMap(x=>x.versions.map((v,i)=>({file:v.file,label:x.name+' v'+(i+1)})))
 if(!images.length)return toast('请先导入或生成图片素材')
 let refs=[...r.refs]
 modal('选择素材','<p>按勾选顺序挂载。首尾帧模式最多两张。</p><div class="pick">'+images.map((x,i)=>'<label><img src="'+media(x.file)+'"><input type="checkbox" value="'+i+'" '+(refs.includes(x.file)?'checked':'')+'>'+esc(x.label)+'</label>').join('')+'</div>',()=>update(r.id,{refs,mode:refs.length?(r.mode==='text_to_video'?'ingredients_to_video':r.mode):'text_to_video'}))
 const picker=$('modal').querySelector('.pick')
 function numbers(){
  picker.querySelectorAll('input').forEach(box=>{
   box.parentElement.dataset.order=refs.indexOf(images[box.value].file)+1
  })
 }
 numbers()
 picker.onchange=e=>{
  const file=images[e.target.value].file
  refs=refs.filter(f=>f!==file)
  if(e.target.checked){
   if(r.mode==='frames_to_video'&&refs.length>=2){e.target.checked=false;return toast('首尾帧最多两张')}
   refs.push(file)
  }
  numbers()
 }
}
function update(id,fields){
 return act('edit',{id,...fields})
}
$('cards').oninput=e=>{
 const field=e.target.dataset.field
 if(field&&e.target.tagName!=='SELECT')queueEdit(e.target.closest('article').id,{[field]:e.target.value})
}
$('cards').onfocusout=e=>{
 if(e.target.dataset.field&&!working)saveEdits()
}
$('cards').onchange=e=>{
 if(e.target.tagName!=='SELECT')return
 const field=e.target.dataset.field
 const id=e.target.closest('article').id
 const value=e.target.value
 const row=state.rows.find(r=>r.id===id)
 if(field==='mode'&&value==='frames_to_video'&&row.refs.length>2){
  e.target.value=row.mode
  return toast('请先将挂载素材减至两张以内')
 }
 return update(id,{[field]:value,...(field==='mode'&&value==='text_to_video'?{refs:[]}:{})})
}
$('cards').onclick=async e=>{
 const b=e.target.closest('button')
 if(!b)return
 if(b.dataset.op==='sync')return syncMedia()
 const op=b.dataset.op,id=b.closest('article').id,r=state.rows.find(x=>x.id===id),index=+b.closest('[data-index]')?.dataset.index
 if(op==='star')return update(id,{star:!r.star})
 if(op==='attach')return attach(r)
 if(op==='remove')return update(id,{refs:r.refs.filter((_,i)=>i!==index)})
 if(op==='choose')return act('choose',{id,index})
 if(op==='preview'||op==='zoom'){
  const file=op==='preview'?r.versions[index].shot:r.versions[index].file
  return modal(op==='preview'?'留档截图':'图片预览 · v'+(index+1),`<img alt="版本预览" src="${media(file)}">`)
 }
 if(op==='up'||op==='down')return act('move',{id,step:op==='up'?-1:1})
 if(op==='back'){view(2);focusRow(id);return}
 if(op==='delete'){
  const remove=()=>act('delete',{id})
  if(!r.prompt.trim()&&!r.versions.length&&!r.refs.length)return remove()
  return modal('删除任务','<p>将从列表中移除该任务，已保存的本地文件和云端项目会保留。</p>',remove)
 }
 if(op==='rerun'){
  if(r.status==='failed'||r.error)return confirmRetry(()=>act('run',{id}))
  return act('run',{id})
 }
}
function confirmRetry(run){
 modal('确认重新生成','<p>重新生成可能再次消耗额度。若已经提交，请先到网页核对结果或手动下载。</p>',run)
}
$('theme').onclick=()=>{$('theme').innerHTML=icon(document.documentElement.classList.toggle('dark')?'sun':'moon')}
$('login').onclick=async()=>{
 if(openingFlow||locked())return
 const {auth}=state
 openingFlow=true
 renderLogin(auth)
 try{
  const res=await request('/ui/api/auth/open-flow',profileScope())
  if(!sameProfile(auth)||working)return
  if(res.message)toast(res.message)
  await refresh()
 }catch(error){if(sameProfile(auth))toast(error.message)}
 finally{openingFlow=false;if(state)renderStatus()}
}
const fields={prompt_input:'提示词输入框',generate_button:'开始生成',upload_image_trigger:'上传图片',download_button:'下载结果'}
$('settings').onclick=async()=>{
 if(!state?.auth)return toast('工作台状态尚未就绪，请稍后再试')
 if(locked())return
 const {auth}=state
 try{
  await saveEdits()
  const result=await request('/ui/api/selectors')
  if(!sameProfile(auth)||locked())return
  selectors=result.selectors||{}
 }catch(error){if(sameProfile(auth))toast(error.message);return}
 $('pace').disabled=$('folder').disabled=!state.name
 $('profiles').innerHTML=options([...new Set([...(auth.profiles||[]),auth.profile])],auth.profile)
 $('pace').value=state.pace
 $('adapt').innerHTML=Object.entries(fields).map(([key,label])=>'<label>'+label+'<textarea id="'+key+'" rows="1" spellcheck="false">'+esc(selectors[key]?.[0])+'</textarea></label>').join('')
 $('drawer').showModal()
 $('adapt').querySelectorAll('textarea').forEach(field=>{
  field.oninput=()=>{
   field.style.height='auto'
   field.style.height=Math.max(34,field.scrollHeight+2)+'px'
  }
  field.oninput()
 })
}
$('switch').onclick=$('createProfile').onclick=async e=>{
 if(locked())return
 const profile_name=e.target.id==='switch'?$('profiles').value:$('profile').value.trim()
 if(!profile_name)return
 working='switch_profile'
 ++revision
 ++scanVersion
 lockControls()
 renderStatus()
 $('report').textContent=''
 try{
  const res=await request('/ui/api/auth/switch-profile',{profile_name,...profileScope()})
  if(res.ok&&res.profile!==state.auth.profile){
   clearProfile()
   // 切换后即使新状态请求失败，也不保留旧账号的界面。
   state={auth:{state:'disconnected'},projects:[],rows:[],order:[]}
   render()
   state=undefined
  }
  $('drawer').close()
  toast(res.note||'配置已切换')
  await refresh(true)
 }catch(error){toast(error.message)}
 finally{
  working=''
  if(state){lockControls();renderStatus()}
  else $('settings').disabled=false
 }
}
$('pace').onchange=()=>act('pace',{pace:$('pace').value})
$('folder').onclick=()=>act('open')
$('check').onclick=async()=>{
 if(locked())return
 const ticket=++scanVersion
 $('report').textContent='检测中…'
 try{
  const res=await request('/ui/api/selectors/check',{dump_dom:false,...profileScope()})
  if(ticket!==scanVersion)return
  const report=res.report||res
  $('report').textContent=report.critical_ok?'已识别输入框与生成按钮':'请登录并检查页面适配'
 }catch(error){
  if(ticket!==scanVersion)return
  $('report').textContent=''
  toast(error.message)
 }
}
$('save').onclick=async()=>{
 if(locked()||!selectors)return
 for(const key of Object.keys(fields)){
  const v=$(key).value.trim()
  if(v)selectors[key]=[v,...(selectors[key]||[]).filter(x=>x!==v)]
 }
 await request('/ui/api/selectors/save',{selectors});toast('适配已保存')
}
function schedulePoll(){
 clearTimeout(pollTimer)
 pollTimer=setTimeout(poll,state?.busy||state?.syncing?1000:3500)
}
async function poll(){
 if(polling)return
 polling=true
 try{if(!working&&!pending.size&&!flushing)await refresh()}
 catch(error){toast(error.message)}
 finally{polling=false;schedulePoll()}
}
poll()
