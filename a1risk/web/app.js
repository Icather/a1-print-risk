const $ = id => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem("local");
if (token) sessionStorage.setItem("local", token);
history.replaceState(null, "", "/");
const labels = {visibly_complete:"外观完成",visible_failure:"炸单",unknown:"无法判断"};
const reasons = {spaghetti:"炒面",nozzle_blob:"裹头",detached:"脱板",warp:"翘边",support:"支撑倒塌",overhang:"悬空底面质量差",bridge:"桥接下垂",first_layer:"首层异常",shift:"错层",delamination:"层间开裂",stringing:"拉丝",extrusion:"挤出异常",underextrusion:"欠挤出",clog:"堵头",surface:"表面粗糙",other:"其他或不确定"};
const stateNames = {completed:"机器已完成",failed:"设备报错",aborted:"已终止",cancelled:"已取消",printing:"打印中",interrupted:"终态缺失"};
let info, selected, filter = "all", timer, loaded;
function message(text) {
  clearTimeout(timer);
  const box = $("toast");
  ($("dialog").open ? $("modal") : document.body).append(box);
  box.textContent = text;
  box.hidden = false;
  timer = setTimeout(()=>box.hidden=true,4400);
}
async function api(name,data={}) {
  const resp = await fetch("/api/"+name,{method:"POST",headers:{"Content-Type":"application/json",Authorization:"Bearer "+token},body:JSON.stringify(data)});
  if (resp.status===403) throw Error("本地会话已失效，请从套件重新打开页面");
  const result = await resp.json();
  if (!resp.ok) throw Error(result.error || "操作失败");
  return result;
}
function click(element,cb) {
  element.onclick = async event=>{
    event.preventDefault();
    element.disabled=true;
    try { await cb(); } catch (err) { message(err.message); }
    finally {element.disabled=false;}
  };
}
function button(parent,text,fn,cls="") {
  const b=document.createElement("button");
  b.type="button"; b.className=cls; b.textContent=text;
  click(b,fn); parent.append(b); return b;
}
function tag(parent,name,text,cls="") {
  const el=document.createElement(name); el.textContent=text; el.className=cls;
  parent.append(el); return el;
}
function modal(title) {
  $("modalTitle").textContent=title;
  $("body").replaceChildren(); $("actions").replaceChildren();
  $("toast").hidden=true;
  if (!$("dialog").open) $("dialog").showModal();
  return $("body");
}
function field(title,value="",type="text") {
  const label=tag($("body"),"label",title);
  const input=document.createElement("input");
  input.type=type; input.autocomplete="off";
  if (type==="checkbox") {input.checked=!!value;label.prepend(input);}
  else {input.value=value;label.append(input);}
  return input;
}
function action(text,fn,cls="primary"){return button($("actions"),text,fn,cls);}
function time(value) {
  return value?new Date(value).toLocaleString("zh-CN",{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false}):"时间待确认";
}
function rows(){
  return info.records.filter(r=>filter==="all" || r.review_group===filter);
}
function printName(r) {
  const mat=Array.isArray(r.material)?r.material.join("/"):r.material;
  return (mat||"材料待确认")+" · "+(r.layers||"—")+" 层 · "+(r.grams??"—")+" g";
}
function render() {
  const jobs=rows();
  selected=jobs.find(r=>r.id===selected?.id) || jobs[0];
  $("jobs").replaceChildren();
  for (const row of jobs) {
    const b=button($("jobs"),"",()=>{selected=row;render();},"job"+(row===selected?" on":""));
    tag(b,"span",row.excluded?"已排除":row.status,"tag"+(row.review_group==="ready"?" good":""));
    tag(b,"strong",time(row.day)); tag(b,"p",printName(row));
    tag(b,"p",(stateNames[row.state]||row.state)+" · "+(row.video_released?"录像已清理":row.video?"已归档录像":row.capture?.text||(row.state==="printing"?"尚未归档":"暂无录像")));
  }
  $("none").hidden=!!selected; $("detail").hidden=!selected;
  $("none").querySelector("h2").textContent=info.records.length?"此筛选下暂无记录":"这里还没有打印记录";
  $("none").querySelector("p").hidden=$("start").hidden=!!info.records.length;
  if(!selected) return;
  const r=selected;
  $("title").textContent=printName(r);
  $("sub").textContent=time(r.day)+" · 盘号 "+(r.plate??"待确认")+" · "+(stateNames[r.state]||r.state)+(r.print_progress?"  "+r.print_progress:"");
  $("exclude").textContent=r.excluded?"恢复贡献":"排除此单";
  $("current").textContent=r.label?(r.origin==="human"?"人工 · ":"视觉 · ")+labels[r.label]+(r.reason?" · "+reasons[r.reason]:""):r.status;
  if(r.annotation){
    const a=r.annotation;
    $("current").textContent=[r.label==="visible_failure"?"炸单":"成品有瑕疵",...a.issues.map(k=>k==="other"&&r.custom_issue?r.custom_issue:reasons[k]),
      a.layer?"第 "+a.layer+" 层":"",a.regions.length?"有区域标注，桌面版可查看":""
    ].filter(Boolean).join(" · ");
  }
  $("causes").hidden=true;
  document.querySelectorAll("[data-label]").forEach(b=>{
    b.classList.toggle("on",r.label===b.dataset.label);
    b.disabled=r.state==="printing"||!!r.capture?.finalizing;
  });
  if (loaded!==r.id+r.version+(r.capture?.text||"")) loadFrames(r);
}
async function loadFrames(r){
  const id=loaded=r.id+r.version+(r.capture?.text||"");
  $("thumbs").replaceChildren(); $("photo").hidden=true; $("empty").hidden=false;
  $("empty").textContent=r.video_released?"本地录像已清理，打印记录和标注仍保留。":r.video?"正在读取本机录像…":r.capture?.text||(r.state==="printing"?"本盘尚未归档 · 暂无跟拍状态":"暂无录像，可根据现场结果复核");
  if(!r.video) return;
  try {
    const res=await api("frames",{id:r.id});
    if (loaded!==id) return;
    if(!res.frames.length) throw Error("未能解码关键帧");
    let current;
    for(const [i,frame] of res.frames.entries()){
      const url="data:image/jpeg;base64,"+frame;
      const b=button($("thumbs"),"",()=>{
        current?.classList.remove("on"); b.classList.add("on"); current=b;
        $("photo").src=url; $("photo").hidden=false; $("empty").hidden=true;
      });
      const img=tag(b,"img","");img.src=url;img.alt="第 "+(i+1)+" 个采样画面";
      if(i===res.frames.length-1) b.click();
    }
  }catch(e){if(loaded===id)$("empty").textContent=e.message;}
}
async function refresh(){
  info=await api("summary");
  const rec=info.recorder;
  $("pair").textContent=rec.running?"● 采集器运行中 · "+rec.host:"连接打印机";
  $("record").textContent=rec.running?(rec.paused?"正在停止…":"记录已开 · 点击关闭"):"记录已关 · 点击开启";
  $("record").disabled=rec.running&&rec.paused;
  const n=info.records.filter(r=>r.review_group==="ready").length;
  $("desc").textContent=info.records.length+" 次实打 · 已归档录像 "+info.records.filter(r=>r.video).length+" 段 · "+n+" 条可贡献的人工样本";
  $("receiver").textContent="接收库已复核 "+info.received+" 条 · 自动同步"+(info.auto?"已开启":"已关闭");
  $("warning").textContent=info.error||rec.error||"";
  $("warning").hidden=!$("warning").textContent;
  render();
}
async function review(label,reason=null){
  if(selected.annotation&&!confirm("改判会替换已有的层数和涂绘标注。保留标注请使用桌面版编辑，确认改判？"))return;
  const item=selected;
  const unrecorded=!item.video && label!=="unknown";
  if(unrecorded && !confirm("此单没有录像。请核对本盘实物和结果，确认反馈准确后再保存。不确定请选「无法判断」。")) return;
  await api("review",{id:item.id,version:item.version,label,reason,confirmed_without_video:unrecorded});
  await refresh(); message("已保存复核结果"+(info.auto?"，将在下一轮同步":""));
}
function pair(){
  const b=modal("连接局域网 A1");
  const rec=info.recorder;
  if(rec.running){
    tag(b,"p","采集器正在运行 · "+rec.host);
    tag(b,"p",({printing:"正在打印 · "+rec.progress_text,ready:"等待下一单",collecting:"等待录像写入",pairing:"正在连接设备"})[rec.stage]||rec.stage);
    tag(b,"p","录像可选。没有录像时需本人确认反馈准确。关闭贡献页后，采集进程仍会运行。");
    action("停止设备采集",async()=>{
      if(!confirm("确定暂停本机记录？打印机将继续打印。"))return;
      await api("stop");$("dialog").close();message("已通知采集器停止");setTimeout(()=>refresh().catch(e=>message(e.message)),2500);
    },"");
    return;
  }
  if(rec.cloud){tag(b,"p","请从桌面版开启此账号设备的记录。");return;}
  tag(b,"p","可从 Studio 自动发现设备和证书。记录包含任务及切片。开启后也会恢复已配置的自动同步。");
  const ip=field("打印机 IP",rec.host);
  if(rec.choices.length>1) tag(b,"p","Studio 当前连接的地址："+rec.choices.join("、"));
  const code=field("局域网访问码（已配对可留空）","","password");
  const video=field("有延时录像时一并归档",rec.video_enabled,"checkbox");
  action("验证并开始采集",async()=>{
    await api("connect",{host:ip.value.trim(),code:code.value,video:video.checked});
    code.value="";$("dialog").close();await refresh();message("已启动采集");
  });
}
function settings(){
  const b=modal("贡献与同步设置");
  tag(b,"p","将下面的公钥交给接收方登记。公钥可关联同一份本地库历次贡献。");
  tag(b,"pre",info.key);
  button(b,"复制公钥",async()=>{await navigator.clipboard.writeText(info.key);message("已复制");});
  const url=field("接收端地址",info.auto);
  const model=field("本机 Ollama 视觉模型名（留空关闭自动标注）",info.model);
  const auto=field("授权每分钟自动提交已复核样本、更正和撤回",!!info.auto,"checkbox");
  const vision=field("同时分享视觉模型候选标签",info.vision,"checkbox");
  tag(b,"p","自动同步在套件运行时生效，首次会发送全部符合条件的历史样本。暂停后已送达的数据仍在接收端，排除记录并再次同步可以撤回。");
  if(info.last_sync)tag(b,"p","最近收到回执 · "+time(info.last_sync));
  action("退出套件",async()=>{
    await api("quit");$("dialog").close();document.body.textContent="本地套件已退出，自动同步已暂停。打印采集独立运行。";
  },"");
  action("保存设置",async()=>{
    if(auto.checked&&!confirm("确认授权将符合条件的样本持续发送至 "+url.value+" ？"))return;
    await api("auto",{url:url.value,model:model.value,enabled:auto.checked,vision:vision.checked});
    $("dialog").close(); await refresh(); message("设置已保存");
  });
}
function share(){
  const b=modal("选择贡献范围");
  tag(b,"p","明文仅供私下交换，请勿公开。包含切片参数、结果、失败原因、签名公钥和分组去重标识。文件名、设备地址、原始切片与录像留在本机。");
  const url=field("接收端地址（留空则保存离线包）",info.auto);
  const vision=field("包含视觉候选，供单独评估",false,"checkbox");
  const single=field("只处理当前选中记录",false,"checkbox");
  tag(b,"p","默认处理全库，包括已排除或改为无法判断的记录产生的撤回请求。");
  action("检查待分享字段",async()=>{
    const params={url:url.value.trim(),vision:vision.checked,ids:single.checked&&selected?[selected.id]:null};
    const {bundle}=await api("preview",params);
    if(!bundle){message("暂无可提交的变更，请先复核对应实打。");return;}
    const preview=modal("确认贡献内容");
    const count=bundle.records.filter(r=>!r.data).length;
    tag(preview,"p","样本 "+(bundle.records.length-count)+" 条 · 撤回 "+count+" 条 · "+(params.url||"仅保存到本机"));
    tag(preview,"pre",JSON.stringify(bundle,null,2));
    action("返回",share,"");
    action(params.url?"确认发送":"保存贡献包",async()=>{
      const reply=await api(params.url?"send":"download",{...params,signature:bundle.signature});
      if(reply.bundle){
        const a=document.createElement("a");
        a.href=URL.createObjectURL(new Blob([JSON.stringify(reply.bundle)],{type:"application/json"}));
        a.download="A1贡献_"+new Date().toISOString().slice(0,10)+".a1data";
        a.click();setTimeout(()=>URL.revokeObjectURL(a.href),5000);
      }
      $("dialog").close();
      message(reply.bundle?"已生成离线贡献包":"接收成功 · 回执 "+reply.receipt.slice(0,12));
      await refresh();
    });
  });
}
$("modal").onsubmit=e=>e.preventDefault();
$("close").onclick=()=>$("dialog").close();
$("dialog").onclose=()=>{$("body").replaceChildren();$("actions").replaceChildren();};
for(const id of ["pair","start"])click($(id),pair);
click($("record"),async()=>{
  if(!info.recorder.running){pair();return;}
  await api("stop");message("正在停止本机记录，不影响打印");await refresh();
  setTimeout(()=>refresh().catch(e=>message(e.message)),1500);
});
click($("settings"),settings);click($("share"),share);
click($("pool"), async()=>{
  const data = await api("pool");
  const b = modal("接收库");
  tag(b,"strong","人工复核样本 "+data.reviewed+" 条 · 其中炸单 "+data.failures+" 条");
  tag(b,"p","有效贡献 "+data.active+" 条 · 视觉候选 "+data.vision+" 条 · 重复或冲突的人工记录 "+data.held+" 条");
  const m=data.metrics;
  tag(b,"p","独立刀路 "+m.toolpath_groups+" 组 · "+(m.status==="evaluated"?
    "留组 Brier 分数 "+m.group_balanced_brier.toFixed(3)+"，常数基线 "+m.constant_group_balanced_brier.toFixed(3):
    "独立样本不足，暂缓评分"));
  tag(b,"p","同段录像只计一次，标签相互冲突的同级样本会暂缓训练。");
  const weak=field("导出时包含视觉候选",false,"checkbox");
  const dest=tag(b,"pre","导出到本机数据目录，格式为 JSONL。");
  action("导出训练集",async()=>{
    const result=await api("export-pool",{vision:weak.checked});
    dest.textContent="已导出 "+result.samples+" 条\n"+result.file;
  });
});
click($("exclude"),async()=>{
  const value=!selected.excluded;
  await api("exclude",{id:selected.id,version:selected.version,value});
  await refresh();message(value?"已排除。已分享的记录将在下次提交时撤回。":"已更新贡献范围");
});
for(const b of document.querySelectorAll("[data-filter]"))click(b,()=>{
  document.querySelector("nav .on").classList.remove("on");b.classList.add("on");filter=b.dataset.filter;render();
});
for(const b of document.querySelectorAll("[data-label]"))click(b,async()=>{
  if(b.dataset.label==="visible_failure"){$("causes").hidden=false;return;}
  await review(b.dataset.label);
});
for(const [key,name] of Object.entries(reasons))button($("reasons"),name,()=>review("visible_failure",key));
button($("reasons"),"手动输入",()=>{
  const item=selected;
  const body=modal("手动输入问题类型");
  const input=field("问题类型（最多 80 字）",item.custom_issue||"");
  input.maxLength=80;
  input.placeholder="例如：接缝鼓包";
  tag(body,"p","保存为炸单主因，保留其余标注。手动输入的原文仅存本机，贡献时归入「其他」。");
  action("保存标注",async()=>{
    const text=input.value.trim();
    if(!text){input.focus();throw Error("请填写问题类型");}
    if(!item.video&&!confirm("此单没有录像。请核对本盘实物和结果，确认反馈准确后再保存。"))return;
    const note=item.annotation||{issues:[],layer:null,regions:[]};
    await api("review",{id:item.id,version:item.version,label:"visible_failure",custom_issue:text,
      annotation:{...note,issues:["other",...note.issues.filter(k=>k!=="other")]},
      share_annotation:item.share_annotation,onset_frame:item.onset_frame,confirmed_without_video:!item.video});
    $("dialog").close();await refresh();message("已保存标注，手动输入的原文仅存本机");
  });
  input.focus();
});
click($("import"),()=>$("file").click());
$("file").onchange=async()=>{
  const file=$("file").files[0]; $("file").value="";
  if(!file)return;
  try{
    if(file.size>2097152)throw Error("文件超过 2 MiB");
    const bundle=JSON.parse(await file.text());
    const b=modal("导入本机接收库");
    tag(b,"p","确认此来源可信后导入。将校验签名，按版本处理更正、重复和撤回。");
    tag(b,"pre","公钥 "+bundle.author+"\n共 "+bundle.records.length+" 条");
    action("确认导入",async()=>{
      const r=await api("import",{bundle});
      $("dialog").close();await refresh();
      message("新增 "+r.added+" · 更新 "+r.updated+" · 撤回 "+r.withdrawn+" · 跳过 "+r.skipped);
    });
  }catch(e){message(e.message);}
};
refresh().catch(e=>message(e.message));
setInterval(()=>{if(!$("dialog").open&&$("causes").hidden)refresh().catch(e=>message(e.message));},30000);
