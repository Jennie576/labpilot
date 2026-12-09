"use strict";
const $ = id => document.getElementById(id);
let selected = null, run = null, token = "", timer = null, streaming = null, cursor = 0, listFingerprint = "";
const labels = {awaiting_approval:"待确认",running:"执行中",completed:"已完成",failed:"失败",cancelled:"已取消",cancelling:"取消中",pending:"待执行",blocked:"依赖失败"};
function error(message) { $("error").textContent = message; $("error").hidden = !message; }
async function api(path, method="GET", body=null, raw=false) {
  const response = await fetch(path, {method, headers:{"Authorization":"Bearer "+token,"Content-Type":"application/json"}, ...(body!==null?{body:JSON.stringify(body)}:{})});
  if (!response.ok) { const data=await response.json(); throw new Error(data.error || response.statusText); }
  return raw ? response : response.json();
}
async function safe(action) { try { error(""); await action(); } catch(e) { error(e.message); } }
function state(value) { const el=document.createElement("span");el.className="state "+value;el.textContent=labels[value]||value;return el; }
async function refreshList() {
  const data = await api("/api/runs"), fingerprint=JSON.stringify(data.runs);if(fingerprint===listFingerprint)return;listFingerprint=fingerprint;$("runs").replaceChildren();
  if (!data.runs.length) $("runs").textContent="还没有实验，先创建一份计划。";
  data.runs.forEach(item=>{
    const row=document.createElement("div");row.className="run-row";row.setAttribute("role","button");row.tabIndex=0;row.onkeydown=e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();safe(()=>select(item.id));}};
    const info=document.createElement("div"),title=document.createElement("strong"),date=document.createElement("small");
    title.textContent=item.id;date.textContent=new Date(item.created*1000).toLocaleString();
    info.append(title,date);row.append(info,state(item.state));row.onclick=()=>safe(()=>select(item.id));$("runs").append(row);
  });
}
async function refreshDatasets(){const data=await api("/api/datasets");const choice=$("dataset").value;$("dataset").replaceChildren();const option=document.createElement("option");option.value="";option.textContent="内置合成数据";$("dataset").append(option);data.datasets.forEach(d=>{const opt=document.createElement("option");opt.value=d.id;opt.textContent=d.name+" · "+d.samples+" 行";$("dataset").append(opt);});$("dataset").value=choice;}
async function refreshDetail() {
  if (!selected) return;
  const expected=selected, data=await api("/api/runs/"+selected);if(selected!==expected)return;run=data;
  $("run-title").textContent=run.spec.name;$("run-id").textContent=run.id;$("status").textContent=labels[run.state]||run.state;
  $("completed").textContent=run.tasks.filter(t=>t.state==="completed").length+" / "+run.tasks.length;
  $("verified").textContent=run.tasks.filter(t=>t.kind==="verify"&&t.state==="completed").length;
  $("tokens").textContent=run.tokens;$("goal").textContent=run.goal?(run.goal.passed?"通过":"未通过"):"待验收";
  $("approve").disabled=run.state!=="awaiting_approval";
  $("cancel").disabled=["completed","failed","cancelled"].includes(run.state);
  $("resume").disabled=!["completed","failed","cancelled"].includes(run.state);
  $("schedule").disabled=!run.approved_hash;
  $("tasks").replaceChildren();
  run.tasks.forEach(task=>{const tr=document.createElement("tr");[task.logical_key,task.state,task.attempt,task.error||"—"].forEach((value,i)=>{const td=document.createElement("td");if(i===1)td.append(state(value));else td.textContent=value;tr.append(td);});$("tasks").append(tr);});
  $("artifacts").replaceChildren();
  run.artifacts.filter(a=>!a.path.endsWith("checkpoint.json")&&!a.path.endsWith("predictions.json")).forEach(a=>{
    const div=document.createElement("div");div.className="artifact";const name=document.createElement("span");name.textContent=a.path.split(/[\\/]/).slice(-3).join("/")+" · "+a.size+" B";
    const button=document.createElement("button");button.textContent="下载";button.onclick=()=>safe(()=>download("/api/artifacts/"+a.id,a.path.split(/[\\/]/).pop()));div.append(name,button);$("artifacts").append(div);
  });
  if(!run.artifacts.length)$("artifacts").textContent="等待实验产物…";
}
async function download(path,name) {const response=await api(path,"GET",null,true),url=URL.createObjectURL(await response.blob()),a=document.createElement("a");a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
async function select(id) {
  selected=id;cursor=0;$("events").textContent="";if(streaming)streaming.abort();await refreshDetail();streamEvents(id);
}
async function streamEvents(id) {
  streaming=new AbortController();const controller=streaming;
  while(selected===id&&!controller.signal.aborted) {
    try{
      const response=await fetch("/api/runs/"+id+"/stream?after="+cursor,{headers:{Authorization:"Bearer "+token},signal:controller.signal});
      if(!response.ok)throw new Error("事件订阅失败");
      const reader=response.body.getReader(),decoder=new TextDecoder();let buffer="";
      while(true){const {done,value}=await reader.read();if(done)break;buffer+=decoder.decode(value,{stream:true});let boundary;while((boundary=buffer.indexOf("\n\n"))>=0){const chunk=buffer.slice(0,boundary);buffer=buffer.slice(boundary+2);const line=chunk.split("\n").find(l=>l.startsWith("data: "));if(line){const event=JSON.parse(line.slice(6));cursor=event.seq;const item=document.createElement("div");item.textContent=new Date(event.created*1000).toLocaleTimeString()+"  "+event.kind;$("events").append(item);while($("events").children.length>150)$("events").firstChild.remove();$("events").scrollTop=$("events").scrollHeight;}}}
      await refreshDetail();if(run&&["completed","failed","cancelled"].includes(run.state))break;
    }catch(e){if(e.name==="AbortError")return;await new Promise(resolve=>setTimeout(resolve,2000));}
  }
}
$("connect").onclick=()=>safe(async()=>{token=$("token").value.trim();if(!token)throw new Error("请填写访问令牌");await refreshList();await refreshDatasets();$("connection").textContent="已连接";if(timer)clearInterval(timer);timer=setInterval(()=>safe(async()=>{await refreshList();await refreshDetail();}),2500);});
$("csv").onchange=()=>safe(async()=>{if(!token)throw new Error("请先连接工作台");const file=$("csv").files[0];if(!file)return;if(file.size>2000000)throw new Error("CSV 需小于 2 MB");const imported=await api("/api/datasets","POST",{name:file.name,csv:await file.text()});await refreshDatasets();$("dataset").value=imported.id;});
$("create").onclick=()=>safe(async()=>{if(!token)throw new Error("请先连接工作台");const seeds=$("seeds").value.split(",").map(s=>Number(s.trim()));const spec={name:$("name").value,epochs:Number($("epochs").value),samples:Number($("samples").value),seeds,use_worktrees:$("worktrees").checked};if($("dataset").value)spec.dataset_id=$("dataset").value;const created=await api("/api/runs","POST",spec);await refreshList();await select(created.id);});
for(const action of ["approve","cancel","resume"])$(action).onclick=()=>safe(async()=>{if(!run)return;await api("/api/runs/"+selected+"/"+action,"POST",action==="approve"?{spec_hash:run.spec_hash}:{});await refreshDetail();await refreshList();if(action==="resume"||action==="approve"){if(streaming)streaming.abort();streamEvents(selected);}});
$("manifest").onclick=()=>safe(async()=>{if(selected)await download("/api/runs/"+selected+"/manifest","manifest.json");});
$("schedule").onclick=()=>safe(async()=>{if(!selected)return;if(!confirm("每 24 小时重复当前已确认的实验计划？服务运行时会自动执行。"))return;const schedule=await api("/api/runs/"+selected+"/schedule","POST",{interval_seconds:86400});$("answer").textContent="已创建定时任务："+schedule.id+"。可使用 CLI schedules / disable-schedule 管理。";});
$("ask").onclick=()=>safe(async()=>{if(!selected)throw new Error("请先选择实验");$("ask").disabled=true;$("answer").textContent="正在检查实验记录…";try{const result=await api("/api/runs/"+selected+"/chat","POST",{prompt:$("prompt").value||$("prompt").placeholder});$("answer").textContent=result.text;await refreshDetail();}finally{$("ask").disabled=false;}});
window.addEventListener("beforeunload",()=>{if(streaming)streaming.abort();if(timer)clearInterval(timer);});
