const $=id=>document.getElementById(id)
const esc=s=>String(s??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;')
const modes=[{}, {image:'制作图片',character:'创建角色'}, {text_to_video:'文生视频',frames_to_video:'让图片动起来',ingredients_to_video:'素材参考'}]
const options=(list,value)=>Object.entries(Array.isArray(list)?Object.fromEntries(list.map(x=>[x,x])):list).map(([k,v])=>'<option value="'+esc(k)+'" '+(k===value?'selected':'')+'>'+esc(v)+'</option>').join('')
const btn=(op,title,cls='')=>'<button data-op="'+op+'" class="'+cls+'">'+title+'</button>'
const media=f=>'/media?project='+encodeURIComponent(state.name)+'&file='+encodeURIComponent(f)
let state,zone=1,editing='',timer,selectors,polling=false,revision=0
const drafts=['','','']
function toast(msg){
 const el=$('toast')||Object.assign(document.createElement('div'),{id:'toast'})
 ;(document.querySelector('dialog[open]')||document.body).append(el)
 el.hidden=false; el.textContent=msg; clearTimeout(timer);timer=setTimeout(()=>el.hidden=true,4200)
}
window.onunhandledrejection=e=>toast(e.reason.message)
async function request(url,body){
 const res=await fetch(url,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})
 const data=await res.json()
 if(!res.ok)throw Error(res.status===400&&typeof data.detail==='string'?data.detail:'操作失败，请检查浏览器和项目状态')
 return data
}
async function refresh(force=false){
 const token=force?++revision:revision
 const next=await request('/studio')
 if(token!==revision)return
 const changed=force||!state||state.busy!==next.busy||JSON.stringify(next.rows)!==JSON.stringify(state.rows)
 state=next
 $('login').textContent=state.auth.state==='connected'&&(state.auth.display_name||state.auth.email)||'登录 Google Flow'
 $('progress').textContent=state.busy?(state.stopping?'本条完成后停止':state.wait?'下一次生成 · '+state.wait+' 秒':'正在生成…'):state.notice
 if(changed)render()
}
async function act(op,fields={}){
 await request('/studio',{project:state.name,zone,op,...fields})
 await refresh(true)
}
function view(n){
 drafts[zone]=$('lines').value
 zone=n;editing=''
 $('lines').value=drafts[n]||''
 $('mode').innerHTML=options(modes[n]||{})
 render()
}
function render(){
 $('projects').innerHTML=(state.name?'':'<option value="">选择项目</option>')+options(state.projects,state.name)
 document.querySelectorAll('nav button').forEach(b=>b.classList.toggle('active',+b.dataset.zone===zone))
 document.querySelector('h1').textContent=['','图片素材','视频生成','选片'][zone]
 $('compose').hidden=zone===3||!state.name
 $('import').hidden=zone!==1
 $('ratio').hidden=zone!==2
 let rows=state.rows.filter(r=>r.zone===Math.min(zone,2))
 const order=state.order
 if(zone===3)rows=rows.filter(r=>r.versions.length).sort((a,b)=>(order.indexOf(a.id)+1||Infinity)-(order.indexOf(b.id)+1||Infinity))
 const failed=rows.filter(r=>r.status==='failed').length
 $('count').textContent=zone===3?'已选 '+order.length+' / '+rows.length+' 个镜头':rows.length+' 条 · '+rows.filter(r=>r.status==='done').length+' 完成 · '+failed+' 失败'
 $('actions').innerHTML=!state.name?'':state.busy?btn('stop','安全停止'):zone===3?btn('export','一键导出已选片段','primary'):btn('failed','重跑全部失败项')+btn('run','开始批量生成','primary')
 $('cards').innerHTML=rows.map(card).join('')||'<div class="empty">'+(!state.name?'新建或选择项目，开始创作':zone===3?'生成视频后，在这里对比各版镜头':zone===1?'导入图片或添加提示词，建立项目素材库':'每行一个镜头，添加后可逐条挂载素材')+'</div>'
 for(const id of ['projects','new','add','import','settings','login'])$(id).disabled=state.busy
 $('cards').querySelectorAll('input,textarea,select,button').forEach(b=>b.disabled=state.busy&&b.dataset.op!=='preview')
}
function card(r){
 const edit=r.id===editing
 const versions=r.versions.map((v,i)=>'<figure class="'+(r.chosen===i?'selected':'')+'" data-index="'+i+'">'+
 (zone===1?'<img loading="lazy" src="'+media(v.file)+'">':'<video controls preload="metadata" src="'+media(v.file)+'"></video>')+
 '<div class="between"><b>v'+(i+1)+'</b>'+(v.shot?btn('preview','截图'):'')+(zone===3?btn('choose',r.chosen===i?'✓ 已选用':'选用此版'):'')+'</div><small>'+esc(v.prompt)+'</small></figure>').join('')
 const status={done:'已完成',running:'生成中 · 第 '+r.attempt+' 次',failed:'失败',pending:'待生成'}
 let html='<article id="'+esc(r.id)+'"><div class="between"><div><b>'+esc(r.id)+'</b>'
 if(zone===1)html+='<input data-field="name" maxlength="40" value="'+esc(r.name)+'"><select data-field="tag">'+options(['人物定妆','场景','道具','其他'],r.tag)+'</select>'+btn('star',r.star?'★ 已收藏':'☆ 收藏',r.star?'star':'')
 if(zone===2)html+='<select data-field="mode">'+options(modes[2],r.mode)+'</select><select data-field="ratio">'+options(['16:9','9:16'],r.ratio)+'</select>'+btn('attach','＋ 挂载素材')
 if(zone===3&&r.chosen!==null)html+='第 '+(state.order.indexOf(r.id)+1)+' 段'+btn('up','↑ 上移')+btn('down','↓ 下移')
 html+='</div><small>'+status[r.status]+'</small></div>'
 if(zone===2)html+='<div class="refs">'+r.refs.map((f,i)=>btn('remove','<img src="'+media(f)+'">'+(r.mode==='frames_to_video'?['首帧','尾帧'][i]||'超出':'参考')+' ×').replace('data-op','data-index="'+i+'" data-op')).join('')+'</div>'
 if(!r.local&&zone!==3)html+=edit?'<textarea rows="3">'+esc(r.prompt)+'</textarea>':'<p>'+esc(r.prompt)+'</p>'
 if(versions)html+='<div class="versions">'+versions+'</div>'
 if(r.error)html+='<div class="error">'+esc(r.error)+'</div>'
 if(!r.local)html+='<div class="tools">'+(zone===3?btn('back','打回重抽 / 改词'):edit?btn('saveEdit','保存修改')+btn('rerun','立即重跑','primary')+btn('cancel','取消'):btn('retry','重试')+btn('edit','改词重跑')+btn('again','再抽一版'))+'</div>'
 return html+'</article>'
}
function modal(title,content,confirm){
 $('modal').innerHTML='<h2>'+title+'</h2>'+content+'<div class="tools"><button id="close">关闭</button>'+(confirm?'<button class="primary" id="confirm">确定</button>':'')+'</div>'
 $('close').onclick=()=>$('modal').close()
 if(confirm)$('confirm').onclick=async()=>{await confirm();$('modal').close()}
 $('modal').showModal()
}
$('new').onclick=()=>modal('新建项目','<input id="name" placeholder="项目名" maxlength="60">',()=>switchProject('create',$('name').value.trim()))
async function switchProject(op,name){
 await act(op,{name})
 drafts.fill('');$('lines').value='';view(1)
}
$('projects').onchange=e=>switchProject('select',e.target.value)
document.querySelector('nav').onclick=e=>{if(e.target.dataset.zone)view(+e.target.dataset.zone)}
$('add').onclick=async()=>{await act('add',{prompt:$('lines').value,mode:$('mode').value,ratio:$('ratio').value});$('lines').value=''}
$('import').onclick=()=>$('files').click()
$('files').onchange=async()=>{
 const files=[...$('files').files];$('files').value=''
 for(const f of files){
  const content=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result.split(',')[1]);reader.onerror=reject;reader.readAsDataURL(f)})
  await act('import',{name:f.name,content})
 }
}
$('actions').onclick=async e=>{
 const op=e.target.dataset.op
 if(op)await act(op==='failed'?'run':op,{failed:op==='failed'})
}
function attach(r){
 const images=state.rows.filter(x=>x.zone===1).flatMap(x=>x.versions.map((v,i)=>({file:v.file,label:x.name+' v'+(i+1)})))
 if(!images.length)return toast('请先导入或生成图片素材')
 let refs=[...r.refs]
 modal('选择素材','<p>按勾选顺序挂载。首尾帧模式最多两张。</p><div class="pick">'+images.map((x,i)=>'<label><img src="'+media(x.file)+'"><input type="checkbox" value="'+i+'" '+(refs.includes(x.file)?'checked':'')+'>'+esc(x.label)+'</label>').join('')+'</div>',()=>update(r.id,{refs,mode:refs.length?(r.mode==='text_to_video'?'ingredients_to_video':r.mode):'text_to_video'}))
 $('modal').querySelector('.pick').onchange=e=>{const file=images[e.target.value].file;refs=refs.filter(f=>f!==file);if(e.target.checked)refs.push(file)}
}
function update(id,fields){
 const area=$(id).querySelector('textarea')
 return act('edit',{id,...(area?{prompt:area.value}:{}),...fields})
}
$('cards').onchange=e=>{
 const field=e.target.dataset.field
 if(field)update(e.target.closest('article').id,{[field]:e.target.value,...(field==='mode'&&e.target.value==='text_to_video'?{refs:[]}:{})})
}
$('cards').onclick=async e=>{
 const b=e.target.closest('button')
 if(!b)return
 const op=b.dataset.op,id=b.closest('article').id,r=state.rows.find(x=>x.id===id),index=+b.closest('[data-index]')?.dataset.index
 if(op==='star')return update(id,{star:!r.star})
 if(op==='attach')return attach(r)
 if(op==='remove')return update(id,{refs:r.refs.filter((_,i)=>i!==index)})
 if(op==='choose')return act('choose',{id,index})
 if(op==='preview')return modal('留档截图','<img style="height:auto" src="'+media(r.versions[index].shot)+'">')
 if(op==='up'||op==='down')return act('move',{id,step:op==='up'?-1:1})
 if(op==='back'||op==='edit'){
  if(zone===3)view(2)
  editing=id;render();$(id).scrollIntoView({block:'center'});$(id).querySelector('textarea').focus();return
 }
 if(op==='saveEdit'||op==='rerun')await update(id,{})
 editing='';render()
 if(['rerun','again','retry'].includes(op))await act('run',{id})
}
$('theme').onclick=()=>{$('theme').textContent=document.documentElement.classList.toggle('dark')?'☀':'☾'}
$('login').onclick=async()=>{await request('/ui/api/auth/open-flow',{});await refresh()}
const fields={prompt_input:'提示词输入框',generate_button:'开始生成',upload_image_trigger:'上传图片',download_button:'下载结果'}
$('settings').onclick=async()=>{
 $('profiles').innerHTML=options([...new Set([...state.auth.profiles,state.auth.profile])],state.auth.profile)
 $('pace').value=state.pace
 selectors=(await request('/ui/api/selectors')).selectors
 $('adapt').innerHTML=Object.entries(fields).map(([key,label])=>'<label>'+label+'<input id="'+key+'" value="'+esc(selectors[key][0])+'"></label>').join('')
 $('drawer').showModal()
}
$('switch').onclick=$('createProfile').onclick=async e=>{
 const profile_name=e.target.id==='switch'?$('profiles').value:$('profile').value.trim()
 if(!profile_name)return
 const res=await request('/ui/api/auth/switch-profile',{profile_name})
 $('drawer').close();toast(res.note||'配置已切换');await refresh()
}
$('pace').onchange=()=>act('pace',{pace:$('pace').value})
$('folder').onclick=()=>act('open')
$('check').onclick=async()=>{
 $('report').textContent='检测中…'
 const res=await request('/ui/api/selectors/check',{dump_dom:false})
 const report=res.report||res
 $('report').textContent=report.critical_ok?'已识别输入框与生成按钮':'请登录并检查页面适配'
}
$('save').onclick=async()=>{
 for(const key of Object.keys(fields)){
  const v=$(key).value.trim()
  if(v)selectors[key]=[v,...selectors[key].filter(x=>x!==v)]
 }
 await request('/ui/api/selectors/save',{selectors});toast('适配已保存')
}
async function poll(){
 if(polling)return
 polling=true
 try{await refresh()}finally{polling=false;setTimeout(poll,state?.busy?1000:3500)}
}
$('mode').innerHTML=options(modes[1])
poll()