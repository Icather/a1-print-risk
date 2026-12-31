const $ = id => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem("local");
if (token) sessionStorage.setItem("local", token);
history.replaceState(null, "", "/");
const labels = {visibly_complete:"外观完成",visible_failure:"炸单",unknown:"无法判断"};
const reasons = {spaghetti:"炒面",nozzle_blob:"裹头",detached:"脱板",warp:"翘边",support:"支撑倒塌",overhang:"悬空底面质量差",bridge:"桥接下垂",first_layer:"首层异常",shift:"错层",delamination:"层间开裂",stringing:"拉丝",extrusion:"挤出异常",underextrusion:"欠挤出",clog:"堵头",surface:"表面粗糙",other:"其他或不确定"};
const stateNames = {completed:"机器已完成",failed:"设备报错",aborted:"已终止",cancelled:"已取消",printing:"打印中",interrupted:"终态缺失"};
const finishedStates = new Set(["completed","failed","aborted","cancelled"]);
const annotationLimit = 128;
let info, selected, filter = "all", timer, loaded;
let startingRecorder = false;
const motionPreference = matchMedia("(prefers-reduced-motion: reduce)");
const transitions = new WeakMap();
function reveal(element, distance=4, opacity=.82, duration=165) {
  transitions.get(element)?.cancel();
  if (motionPreference.matches || typeof element.animate !== "function") return;
  const animation = element.animate([
    {opacity, transform:"translateY(" + distance + "px)"},
    {opacity:1, transform:"none"}
  ], {duration, easing:"cubic-bezier(.2,.7,.3,1)"});
  transitions.set(element, animation);
}
function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}
const jobViews = new Map();
function message(text) {
  clearTimeout(timer);
  const box = $("toast");
  ($("dialog").open ? $("modal") : document.body).append(box);
  box.textContent = text;
  box.hidden = false;
  reveal(box, 4, .56, 150);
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
    if (element.getAttribute("aria-busy") === "true") return;
    try {
      const task = cb();
      if (task?.then) {
        element.setAttribute("aria-busy","true");
        await task;
      }
    } catch (err) { message(err.message); }
    finally { element.removeAttribute("aria-busy"); }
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
  if (matchMedia("(pointer: fine)").matches) {
    queueMicrotask(()=>{
      const input = $("body").querySelector("input:not([type=checkbox])");
      if ($("dialog").open) input?.focus({preventScroll:true});
    });
  }
  return $("body");
}
function field(title,value="",type="text",parent=$("body")) {
  const label=tag(parent,"label",title);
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
  return info.records.filter(r=>filter==="all" || r.review_group===filter || (filter==="contributed" && r.contribution));
}
function printName(r) {
  const mat=Array.isArray(r.material)?r.material.join("/"):r.material;
  return (mat||"材料待确认")+" · "+(r.layers||"—")+" 层 · "+(r.grams??"—")+" g";
}
function jobView(row, list) {
  let view = jobViews.get(row.id);
  if (!view) {
    const b=button(list,"",()=>{
      if (selected?.id === row.id) return;
      selected=row;
      render("record");
    },"job");
    view = {
      button:b,
      status:tag(b,"span","","tag"),
      day:tag(b,"strong",""),
      data:tag(b,"p","","data"),
      summary:tag(b,"p",""),
      contribution:tag(b,"p","","good")
    };
    jobViews.set(row.id, view);
  }
  const active = row.id === selected.id;
  view.button.classList.toggle("on", active);
  view.button.setAttribute("aria-pressed", String(active));
  const tone = row.excluded ? "" : row.label === "visible_failure" || row.state === "failed" ? "failure"
    : row.state === "printing" ? "printing" : row.review_group === "ready" ? "good"
    : row.review_group === "pending" ? "pending" : "";
  view.status.className = "tag " + tone;
  setText(view.status, row.excluded?"已排除":row.status);
  setText(view.day, time(row.day));
  setText(view.data, printName(row));
  const capture = row.video_released?"录像已清理":row.video?"已归档录像":row.capture?.text||(row.state==="printing"?"尚未归档":"暂无录像");
  setText(view.summary, (row.unconfirmed?"状态待核":stateNames[row.state]||row.state)+" · "+capture);
  view.contribution.hidden = !row.contribution;
  if (row.contribution) setText(view.contribution, "已贡献 · " + row.contribution);
  return view.button;
}
function syncJobs(jobs) {
  const list = $("jobs");
  const focused = document.activeElement;
  for (const [index,row] of jobs.entries()) {
    const view = jobView(row, list);
    const at = list.children[index];
    if (at !== view) list.insertBefore(view, at ?? null);
  }
  while (list.children.length > jobs.length) list.lastElementChild.remove();
  if (focused !== document.activeElement && focused.parentElement === list) focused.focus({preventScroll:true});
}
function setCauses(visible) {
  const area = $("causes");
  area.hidden = !visible;
  document.querySelector("[data-label=visible_failure]").setAttribute("aria-expanded", String(visible));
  if (visible) reveal(area, 4, .74, 175);
}
function annotationEntries(row) {
  if (row.annotation?.entries?.length) return row.annotation.entries;
  if (!row.annotation && !row.model_strokes) return [];
  return [{
    issues:row.annotation?.issues ?? (row.reason ? [row.reason] : []),
    layer:row.annotation?.layer ?? null,
    regions:row.annotation?.regions ?? [],
    custom_issue:row.custom_issue ?? null,
    onset_frame:row.onset_frame ?? null,
    model_strokes:row.model_strokes ?? 0
  }];
}
function issueNames(entry) {
  return entry.issues.map(key=>key==="other" && entry.custom_issue ? entry.custom_issue : reasons[key] ?? key);
}
function hasStrokes(entry) { return entry.model_strokes > 0 || entry.regions.length > 0; }
function annotationDetails(entry) {
  const details=[];
  if (entry.model_strokes) details.push("三维笔迹 " + entry.model_strokes + " 笔");
  if (entry.regions.length) details.push("画面笔迹 " + entry.regions.length + " 笔");
  if (entry.onset_frame != null) details.push("已定位首次出现画面");
  return details.join(" · ");
}
function showAnnotationSummary(entries) {
  const list=$("layerSummary");
  list.replaceChildren();
  list.hidden=!entries.length;
  for (const entry of entries) {
    const li=tag(list,"li","");
    const layer=entry.layer == null ? "层号未填" : "第 " + entry.layer + " 层";
    tag(li,"strong",layer);
    tag(li,"span",issueNames(entry).join("、") || "问题类型未填");
    const details=annotationDetails(entry);
    if (details) tag(li,"small",details);
  }
}
function render(interaction="refresh") {
  const jobs=rows();
  selected=jobs.find(r=>r.id===selected?.id) || jobs[0];
  syncJobs(jobs);
  $("none").hidden=!!selected; $("detail").hidden=!selected;
  setText($("none").querySelector("h2"),info.records.length?"此筛选下暂无记录":"这里还没有打印记录");
  $("none").querySelector("p").hidden=$("start").hidden=!!info.records.length;
  if (interaction === "filter") reveal(jobs.length ? $("jobs") : $("none"), 4, .79, 145);
  if(!selected) return;
  if (interaction !== "refresh") reveal($("detail"));
  const r=selected;
  $("title").textContent=printName(r);
  $("sub").textContent=time(r.day)+" · 盘号 "+(r.plate??"待确认")+" · "+(stateNames[r.state]||r.state)+(r.print_progress?"  "+r.print_progress:"");
  $("noVideoNote").hidden=!!r.video || !finishedStates.has(r.state);
  $("exclude").textContent=r.excluded?"恢复纳入":"排除此单";
  $("exclude").classList.toggle("destructive", !r.excluded);
  const entries=annotationEntries(r);
  const result=entries.length && r.label==="visibly_complete" ? "成品有瑕疵" : labels[r.label];
  $("current").textContent=r.label?(r.origin==="human"?"人工 · ":"视觉 · ")+result+(r.reason && !entries.length?" · "+reasons[r.reason]:""):r.status;
  $("editLayers").disabled=!finishedStates.has(r.state) || !!r.capture?.finalizing;
  showAnnotationSummary(entries);
  setCauses(false);
  document.querySelectorAll("[data-label]").forEach(b=>{
    const isSelected = r.label === b.dataset.label;
    b.classList.toggle("on", isSelected);
    b.setAttribute("aria-pressed", String(isSelected));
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
    const thumbs = $("thumbs");
    const fragment = document.createDocumentFragment();
    function showFrame(button, url, userInput) {
      if (button === current) return;
      current?.classList.remove("on");
      current?.setAttribute("aria-pressed", "false");
      button.classList.add("on");
      button.setAttribute("aria-pressed", "true");
      current=button;
      const photo = $("photo");
      photo.src=url; photo.hidden=false; $("empty").hidden=true;
      if (userInput) reveal(photo, 0, .7, 130);
    }
    let lastFrame;
    for(const [i,frame] of res.frames.entries()){
      const url="data:image/jpeg;base64,"+frame;
      const b=button(fragment,"",()=>showFrame(b,url,true));
      b.setAttribute("aria-pressed", "false");
      const img=tag(b,"img","");img.src=url;img.alt="第 "+(i+1)+" 个采样画面";
      lastFrame = {button:b, url};
    }
    thumbs.replaceChildren(fragment);
    showFrame(lastFrame.button,lastFrame.url,false);
  }catch(e){if(loaded===id)$("empty").textContent=e.message;}
}
async function refresh(){
  info=await api("summary");
  const ids = new Set(info.records.map(row => row.id));
  for (const id of jobViews.keys()) if (!ids.has(id)) jobViews.delete(id);
  const rec=info.recorder;
  $("pair").textContent=rec.running?"● 采集器运行中 · "+rec.host:canResume(rec)?"连接设置":"连接打印机";
  $("start").textContent=rec.running?"查看采集状态":rec.cloud?"查看云端记录说明":canResume(rec)?"开启本机记录":"连接 A1";
  $("record").textContent=rec.running?(rec.paused?"正在停止…":"记录已开 · 点击关闭"):"记录已关 · 点击开启";
  $("record").disabled=rec.running&&rec.paused;
  $("pair").classList.toggle("running", rec.running);
  $("record").classList.toggle("recording", rec.running && !rec.paused);
  const n=info.records.filter(r=>r.review_group==="ready").length;
  $("desc").textContent=info.records.length+" 次实打 · 已归档录像 "+info.records.filter(r=>r.video).length+" 段 · "+n+" 盘可贡献 · 已贡献 "+info.records.filter(r=>r.contribution).length+" 盘";
  $("warning").textContent=info.error||rec.error||"";
  $("warning").hidden=!$("warning").textContent;
  render();
}
async function review(label,reason=null){
  const item=selected;
  if(annotationEntries(item).length && !confirm("直接改判会清除已有的分层标注和笔迹。确认改判？可选「取消」，再进入「编辑分层标注」保留原标注。"))return;
  const unrecorded=!item.video && label!=="unknown";
  await api("review",{id:item.id,version:item.version,label,reason,confirmed_without_video:unrecorded});
  await refresh(); message("已保存复核结果");
}
function layerEditor(manual=false) {
  const item=selected;
  const entries=annotationEntries(item).map((entry,source_index)=>({
    ...entry, source_index, issues:[...entry.issues], layerInput:String(entry.layer ?? "")
  }));
  const blank=()=>({issues:[],layer:null,layerInput:"",regions:[],custom_issue:null,onset_frame:null,model_strokes:0});
  if (!entries.length) {
    entries.push(blank());
    if (item.reason) entries[0].issues.push(item.reason);
  }
  const maxLayer=Math.min(item.layers || 50000, 50000);
  const body=modal("编辑分层标注");
  tag(body,"p","每个问题都计入统计，整盘结果只计一次。");
  const resultLabel=tag(body,"label","整盘结果","layer-result");
  const result=tag(resultLabel,"select","");
  for (const [key,name] of [["visible_failure","炸单"],["visibly_complete","成品有瑕疵"]]) {
    tag(result,"option",name).value=key;
  }
  result.value=(!manual && item.label==="visibly_complete") ? item.label : "visible_failure";
  const editor=tag(body,"div","","layer-editor");
  const sidebar=tag(editor,"div","","layer-navigation");
  const list=tag(sidebar,"div","","layer-list");
  list.setAttribute("role","group");
  list.setAttribute("aria-label","标注条目");
  const panel=tag(editor,"div","","layer-panel");
  let active=0;
  const add=button(sidebar,"添加一条标注",()=>{
    const empty=entries.findIndex(entry=>!entry.layerInput.trim() && !entry.issues.length &&
      !entry.custom_issue && !hasStrokes(entry) && entry.onset_frame==null);
    if (empty<0) entries.push(blank());
    activate(empty<0 ? entries.length-1 : empty).layer.focus();
  });

  function itemTitle(index) { return "第 " + (index+1) + " 条标注"; }
  function activate(index) {
    active=index;
    list.replaceChildren();
    const buttons=entries.map((entry,i)=>{
      const tab=button(list,"",()=>activate(i).tab.focus(),"layer-entry");
      tab.classList.toggle("on",i===active);
      tab.setAttribute("aria-pressed",String(i===active));
      tag(tab,"strong",itemTitle(i));
      const summary=tag(tab,"span","", "layer-entry-summary");
      const update=()=>{
        const layer=entry.layerInput.trim();
        const issues=issueNames(entry);
        summary.textContent=[layer ? "第 " + layer + " 层" : "层号未填", ...issues].join(" · ");
      };
      update();
      return {tab,update};
    });
    add.disabled=entries.length>=annotationLimit;
    add.textContent=add.disabled ? "已达 128 条上限" : "添加一条标注";
    panel.replaceChildren();
    const entry=entries[active];
    const toolbar=tag(panel,"div","","layer-tools");
    tag(toolbar,"strong",itemTitle(active));
    const remove=button(toolbar,"删除此条",()=>{
      if (hasStrokes(entry) || entries.length===1) return;
      entries.splice(active,1);
      activate(Math.min(active,entries.length-1)).tab.focus();
    });
    remove.disabled=hasStrokes(entry) || entries.length===1;
    const layer=field("发生层号（可留空）",entry.layerInput,"text",panel);
    layer.inputMode="numeric";
    layer.placeholder=item.layers ? "1–" + maxLayer : "例如 120";
    const details=tag(panel,"p","","layer-details");
    const updateDetails=()=>{
      const onset_frame=Number(entry.layerInput.trim())===entry.layer ? entry.onset_frame : null;
      const parts=[annotationDetails({...entry,onset_frame})];
      if (hasStrokes(entry)) parts.push("修改笔迹或删除此条请使用桌面版");
      details.textContent=parts.filter(Boolean).join(" · ");
      details.hidden=!details.textContent;
    };
    updateDetails();
    layer.oninput=()=>{entry.layerInput=layer.value; buttons[active].update(); updateDetails();};
    const choices=tag(panel,"fieldset","","layer-issue-set");
    tag(choices,"legend","问题类型（可多选）");
    const grid=tag(choices,"div","","layer-issue-grid");
    const selectedIssues=tag(panel,"p","","layer-issue-order");
    const custom=field("手动输入问题类型（最多 80 字）",entry.custom_issue ?? "","text",panel);
    custom.maxLength=80;
    custom.placeholder="例如：接缝鼓包";
    let other;
    const updateIssues=()=>{
      const names=issueNames(entry);
      selectedIssues.textContent=names.length ? "已选 · " + names.join("、") : "尚未选择问题";
      other.disabled=!!entry.custom_issue;
      other.checked=!entry.custom_issue && entry.issues.includes("other");
      buttons[active].update();
    };
    for (const [key,name] of Object.entries(reasons)) {
      const checkbox=field(name,entry.issues.includes(key),"checkbox",grid);
      if (key==="other") other=checkbox;
      checkbox.onchange=()=>{
        if (checkbox.checked) entry.issues.push(key);
        else entry.issues=entry.issues.filter(issue=>issue!==key);
        updateIssues();
      };
    }
    custom.oninput=()=>{
      entry.custom_issue=custom.value.trim() || null;
      if (entry.custom_issue && !entry.issues.includes("other")) entry.issues.push("other");
      if (!entry.custom_issue && !other.checked) entry.issues=entry.issues.filter(key=>key!=="other");
      updateIssues();
    };
    updateIssues();
    return {layer,custom,tab:buttons[active].tab};
  }

  const initial=activate(0);
  if (manual) queueMicrotask(()=>initial.custom.focus({preventScroll:true}));
  if (!item.video) tag(body,"p","此单没有录像，保存前请亲自核对本盘实物。","layer-no-video");
  const save=action("保存分层标注",async()=>{
    const payload=entries.map((entry,i)=>{
      const text=entry.layerInput.trim();
      const layer=text ? Number(text) : null;
      if (text && (!/^\d+$/.test(text) || !Number.isInteger(layer) || layer<1 || layer>maxLayer)) {
        activate(i).layer.focus();
        throw Error(itemTitle(i) + "的层号须填写 1–" + maxLayer + " 的整数，或留空");
      }
      const issues=!entry.issues.length && layer==null && entry.model_strokes ? ["other"] : entry.issues;
      if (!issues.length && layer==null && !entry.regions.length) {
        activate(i).layer.focus();
        throw Error("请填写" + itemTitle(i) + "的层号或选择问题类型，也可删除空条目");
      }
      return {
        issues,
        source_index:entry.source_index ?? null,
        layer,
        regions:entry.regions,
        custom_issue:entry.issues.includes("other") ? entry.custom_issue : null,
        onset_frame:layer===entry.layer ? entry.onset_frame : null,
        model_strokes:entry.model_strokes
      };
    });
    const controls=[$("close"),save,...body.querySelectorAll("input,button,select")].filter(control=>!control.disabled);
    controls.forEach(control=>{control.disabled=true;});
    try {
      await api("review",{id:item.id,version:item.version,label:result.value,confirmed_without_video:!item.video,
        annotation:{entries:payload}});
      $("dialog").close();
      await refresh();
      message("已保存分层标注");
    } finally {
      controls.forEach(control=>{control.disabled=false;});
    }
  });
}
async function connectRecorder(data,onConnected){
  if(startingRecorder) return;
  startingRecorder=true;
  try {
    await api("connect",data);
    onConnected?.();
    await refresh();
    message("已启动采集");
  } finally {
    startingRecorder=false;
  }
}
function canResume(rec){
  return Boolean(!rec.running && !rec.cloud && rec.paired_lan && rec.host && rec.ca);
}
function startRecorder(){
  const rec=info?.recorder;
  if(!rec || startingRecorder) return;
  if(!canResume(rec)){
    pair();
    return;
  }
  return connectRecorder({resume:true,host:rec.host});
}
function pair(){
  if(startingRecorder) return;
  const b=modal("连接局域网 A1");
  const rec=info.recorder;
  if(rec.running){
    tag(b,"p","采集器正在运行 · "+rec.host);
    tag(b,"p",({printing:"正在打印 · "+rec.progress_text,ready:"等待下一单",collecting:"等待录像写入",pairing:"正在连接设备"})[rec.stage]||rec.stage);
    tag(b,"p","停止本机采集不会中断打印。只关闭页面时，采集进程继续运行。");
    action("停止设备采集",async()=>{
      await api("stop");$("dialog").close();message("已通知采集器停止");setTimeout(()=>refresh().catch(e=>message(e.message)),2500);
    },"");
    return;
  }
  if(rec.cloud){tag(b,"p","请从桌面版开启此账号设备的记录。");return;}
  tag(b,"p","可从 Studio 自动发现设备和证书。记录包含任务及切片。");
  const ip=field("打印机 IP",rec.host);
  if(rec.choices.length>1) tag(b,"p","Studio 当前连接的地址："+rec.choices.join("、"));
  const code=field("局域网访问码（已配对可留空）","","password");
  const video=field("有延时录像时一并归档",rec.video_enabled,"checkbox");
  action("验证并开始采集",()=>connectRecorder({host:ip.value.trim(),code:code.value,video:video.checked},()=>{
    code.value="";
    if ($("body").contains(code)) $("dialog").close();
  }));
}
function settings(){
  modal("本机设置");
  const model=field("本机 Ollama 视觉模型名（留空关闭自动标注）",info.model);
  action("退出本机页面",async()=>{
    await api("quit");clearInterval(refreshTimer);
    $("dialog").close();document.body.textContent="本地页面已退出，打印采集独立运行。";
  },"");
  action("保存设置",async()=>{
    await api("vision-settings",{model:model.value});
    $("dialog").close(); await refresh(); message("设置已保存");
  });
}
$("modal").onsubmit=e=>e.preventDefault();
$("close").onclick=()=>$("dialog").close();
$("dialog").oncancel=event=>{if ($("close").disabled) event.preventDefault();};
$("dialog").onclose=()=>{$("body").replaceChildren();$("actions").replaceChildren();};
click($("pair"),pair);
click($("start"),startRecorder);
click($("record"),async()=>{
  if(!info.recorder.running) return startRecorder();
  await api("stop");message("正在停止本机记录，不影响打印");await refresh();
  setTimeout(()=>refresh().catch(e=>message(e.message)),1500);
});
click($("settings"),settings);
click($("exclude"),async()=>{
  const value=!selected.excluded;
  await api("exclude",{id:selected.id,version:selected.version,value});
  await refresh();message(value?"已排除，打印记录和标注仍保留":"已恢复纳入数据范围");
});
for(const b of document.querySelectorAll("[data-filter]"))click(b,()=>{
  if (filter === b.dataset.filter) return;
  const previous = document.querySelector("nav .on");
  previous.classList.remove("on");
  previous.setAttribute("aria-pressed", "false");
  b.classList.add("on");
  b.setAttribute("aria-pressed", "true");
  filter=b.dataset.filter;render("filter");
});
for(const b of document.querySelectorAll("[data-label]"))click(b,async()=>{
  if(b.dataset.label==="visible_failure"){setCauses($("causes").hidden);return;}
  await review(b.dataset.label);
});
for(const [key,name] of Object.entries(reasons))button($("reasons"),name,()=>review("visible_failure",key));
button($("reasons"),"手动输入",()=>layerEditor(true));
click($("editLayers"),()=>layerEditor());
$("thumbs").addEventListener("keydown", event=>{
  const keys = ["ArrowLeft", "ArrowRight", "Home", "End"];
  if (!keys.includes(event.key)) return;
  const buttons = Array.from($("thumbs").querySelectorAll("button"));
  const index = buttons.indexOf(event.target);
  if (index < 0) return;
  const next = {
    ArrowLeft: Math.max(0,index-1),
    ArrowRight: Math.min(index+1,buttons.length-1),
    Home: 0,
    End: buttons.length-1
  }[event.key];
  event.preventDefault();
  buttons[next].focus();
  buttons[next].click();
});
refresh().catch(e=>message(e.message));
const refreshTimer=setInterval(()=>{if(!$("dialog").open&&$("causes").hidden)refresh().catch(e=>message(e.message));},30000);
